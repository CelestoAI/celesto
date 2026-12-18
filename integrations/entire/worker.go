package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	entire "go.entire.com/entire-sdk-go"
	"go.entire.com/entire-sdk-go/plugin"
	bolt "go.etcd.io/bbolt"
)

// One worker bounds cloud concurrency. Keep the result until Entire accepts it.
func (s *service) worker() {
	for {
		var jobs []job
		err := s.db.View(func(tx *bolt.Tx) error {
			b := tx.Bucket([]byte("jobs"))
			if b == nil {
				return nil
			}
			return b.ForEach(func(_, data []byte) error {
				var j job
				if err := json.Unmarshal(data, &j); err != nil {
					return err
				}
				if !time.Now().Before(j.RetryAt) {
					jobs = append(jobs, j)
				}
				return nil
			})
		})
		if err != nil {
			log.Fatal(err)
		}
		for _, j := range jobs {
			if err := s.process(j); err != nil {
				log.Fatalf("Could not persist delivery %s: %v", j.ID, err)
			}
		}
		time.Sleep(5 * time.Second)
	}
}

func (s *service) process(j job) error {
	inst, err := s.app.Installation(j.Installation, j.Core)
	if err != nil {
		return s.finish(j, err)
	}
	if j.Started.IsZero() {
		j.Started = time.Now().UTC()
		if err := report(inst, j); err != nil {
			j.Started = time.Time{}
			return s.finish(j, err)
		}
		if err := s.db.Update(func(tx *bolt.Tx) error { return save(tx, j) }); err != nil {
			return err
		}
		j.Conclusion, j.Title = s.build(inst, j)
	} else if j.Finished.IsZero() {
		// A restart may have interrupted a billable job. Don't execute it twice.
		j.Conclusion, j.Title = plugin.Failure, "Worker interrupted. Push again to retry."
	}
	if j.Finished.IsZero() {
		j.Finished = time.Now().UTC()
		if err := s.db.Update(func(tx *bolt.Tx) error { return save(tx, j) }); err != nil {
			return err
		}
	}
	if err := report(inst, j); err != nil {
		return s.finish(j, err)
	}
	return s.finish(j, nil)
}

func (s *service) finish(j job, err error) error {
	if err != nil {
		var apiErr *entire.HTTPError
		revoked := errors.As(err, &apiErr) && (apiErr.StatusCode == 403 || apiErr.StatusCode == 404)
		if !revoked && j.Attempts < 7 {
			j.RetryAt = time.Now().Add((5 * time.Second) << j.Attempts)
			j.Attempts++
			log.Printf("Retrying check delivery %s at %s", j.ID, j.RetryAt)
			return s.db.Update(func(tx *bolt.Tx) error { return save(tx, j) })
		}
		log.Printf("Stopped reporting delivery %s after access denial or exhausted retries.", j.ID)
	}
	return s.db.Update(func(tx *bolt.Tx) error { return tx.Bucket([]byte("jobs")).Delete([]byte(j.ID)) })
}

func check(j job) plugin.UpsertRequest {
	run := plugin.Run{Key: "test", Name: "Celesto CI", ExternalID: j.ID, StartedAt: j.Started,
		Status: plugin.InProgress, ExternalUpdatedAt: j.Started, DeadlineAt: j.Started.Add(15 * time.Minute)}
	if !j.Finished.IsZero() {
		run.Status = plugin.Completed
		run.Conclusion = j.Conclusion
		run.ExternalUpdatedAt = j.Finished
		run.CompletedAt = j.Finished
		run.DeadlineAt = time.Time{}
		run.Output = &plugin.Output{Title: j.Title}
	}
	return plugin.UpsertRequest{
		Branch: j.Branch,
		Suite:  plugin.Suite{Key: "ci", Name: "Celesto CI", ExternalID: j.ID},
		Runs:   []plugin.Run{run},
	}
}

func report(inst *plugin.Installation, j job) error {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	_, err := inst.Checks.Upsert(ctx, j.Repo, j.SHA, check(j))
	return err
}

func (s *service) build(inst *plugin.Installation, j job) (plugin.Conclusion, string) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	dir, err := os.MkdirTemp("", "celesto-ci-")
	if err != nil {
		return plugin.Failure, "Could not create the checkout directory."
	}
	defer os.RemoveAll(dir)
	repo, err := inst.Repository(ctx, j.Repo)
	if err != nil {
		return plugin.Failure, "Could not resolve the installed repository."
	}
	auth, err := inst.GitAuthorization(ctx, repo, plugin.Permissions{Contents: plugin.Read})
	if err != nil {
		return plugin.Failure, "Check the plugin's contents:read permission."
	}
	archive, err := snapshot(ctx, dir, repo.CloneURL, j.SHA, auth)
	if err != nil {
		return plugin.Failure, "Could not fetch or archive the pushed commit."
	}
	token := plugin.NewState()
	s.sources.Store(token, archive)
	defer s.sources.Delete(token)
	// The SDK bounds startup, both commands and deletion independently.
	// Killing Python at the checkout deadline would bypass sandbox cleanup.
	cmd := exec.Command("python3", "runner.py")
	cmd.Env = []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + os.Getenv("HOME"),
		"CELESTO_API_KEY=" + os.Getenv("CELESTO_API_KEY"),
		"PLUGIN_ORIGIN=" + s.origin, "SOURCE_TOKEN=" + token,
	}
	err = cmd.Run()
	if err == nil {
		return plugin.Success, ".celesto/ci.sh passed."
	}
	if cmd.ProcessState != nil && cmd.ProcessState.ExitCode() == 2 {
		return plugin.Failure, ".celesto/ci.sh failed. Run bash .celesto/ci.sh to reproduce."
	}
	if cmd.ProcessState != nil && cmd.ProcessState.ExitCode() == 3 {
		return plugin.Failure, "Cleanup failed. Check the Celesto dashboard for a remaining computer and verify computers:admin access."
	}
	return plugin.Failure, "Could not prepare or run the Celesto Cloud sandbox."
}

// Fetch into a bare repository. Only the source archive crosses into the guest.
func snapshot(ctx context.Context, dir, remote, sha, auth string) (string, error) {
	format := "sha1"
	if len(sha) == 64 {
		format = "sha256"
	}
	archive := filepath.Join(dir, "source.tar.gz")
	git := func(args ...string) *exec.Cmd {
		cmd := exec.CommandContext(ctx, "git", args...)
		cmd.Dir = dir
		cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_TERMINAL_PROMPT=0"}
		return cmd
	}
	if err := git("init", "--bare", "--object-format="+format).Run(); err != nil {
		return "", err
	}
	fetch := git("fetch", "--no-tags", "--depth=1", remote, sha)
	fetch.Env = append(fetch.Env, "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=http."+remote+".extraHeader", "GIT_CONFIG_VALUE_0=Authorization: "+auth)
	if err := fetch.Run(); err != nil {
		return "", err
	}
	return archive, git("archive", "--format=tar.gz", "--output="+archive, sha).Run()
}

// A short-lived, single-use capability keeps checkout credentials off the VM.
func (s *service) source(w http.ResponseWriter, r *http.Request) {
	token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if !ok {
		http.NotFound(w, r)
		return
	}
	path, ok := s.sources.LoadAndDelete(token)
	if !ok {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	http.ServeFile(w, r, path.(string))
}
