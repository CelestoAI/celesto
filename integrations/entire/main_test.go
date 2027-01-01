package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.entire.com/entire-sdk-go/plugin"
	bolt "go.etcd.io/bbolt"
)

func TestQueue(t *testing.T) {
	db, err := bolt.Open(filepath.Join(t.TempDir(), "jobs"), 0600, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	s := &service{db: db, project: "allowed"}
	if err := db.Update(func(tx *bolt.Tx) error {
		b, err := tx.CreateBucket([]byte("installs"))
		if err != nil {
			return err
		}
		return b.Put([]byte("install"), []byte(s.project))
	}); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	for _, want := range []bool{true, false} {
		if fresh, err := s.Remember(ctx, "jwt", time.Now().Add(time.Minute)); err != nil || fresh != want {
			t.Fatalf("fresh=%v err=%v", fresh, err)
		}
	}
	sha := strings.Repeat("a", 40)
	for _, event := range []struct{ id, installation, kind, ref string }{
		{"unknown", "other", "ref.updated", "refs/heads/main"},
		{"deleted", "install", "ref.deleted", "refs/heads/main"},
		{"tag", "install", "ref.created", "refs/tags/v1"},
		{"push", "install", "ref.updated", "refs/heads/feature/one"},
	} {
		payload, _ := json.Marshal(plugin.RefChange{Repository: plugin.EventRepository{ID: "repo_1"}, Ref: event.ref, After: sha})
		d := &plugin.Delivery{ID: event.id, InstallationID: event.installation, Event: plugin.Event{Type: event.kind, Payload: payload}}
		if err := s.enqueue(ctx, d); err != nil {
			t.Fatal(err)
		}
	}
	var j job
	read := func(tx *bolt.Tx) error {
		b := tx.Bucket([]byte("jobs"))
		if b == nil || b.Stats().KeyN != 1 {
			return errors.New("expected only the allowed branch push")
		}
		return json.Unmarshal(b.Get([]byte("push")), &j)
	}
	if err := db.View(read); err != nil {
		t.Fatal(err)
	}
	if j.SHA != sha || j.Branch != "feature/one" {
		t.Fatalf("unexpected job %+v", j)
	}
	j.Started = time.Now().UTC()
	running := check(j).Runs[0]
	j.Finished = j.Started.Add(time.Second)
	j.Conclusion = plugin.Failure
	if err := s.finish(j, errors.New("offline")); err != nil {
		t.Fatal(err)
	}
	payload, _ := json.Marshal(plugin.RefChange{Repository: plugin.EventRepository{ID: "repo_1"}, Ref: "refs/heads/main", After: sha})
	duplicate := &plugin.Delivery{ID: "push", InstallationID: "install", Event: plugin.Event{Type: "ref.updated", Payload: payload}}
	if err := s.enqueue(ctx, duplicate); err != nil {
		t.Fatal(err)
	}
	if err := db.View(read); err != nil {
		t.Fatal(err)
	}
	done := check(j).Runs[0]
	if running.Status != plugin.InProgress || done.Status != plugin.Completed || done.Conclusion != plugin.Failure || running.ExternalID != done.ExternalID || j.Attempts != 1 {
		t.Fatal("duplicate or retry lost the original check")
	}
}

func TestPinnedSnapshotAndSingleUseDownload(t *testing.T) {
	remote := t.TempDir()
	git := func(args ...string) string {
		cmd := exec.Command("git", args...)
		cmd.Dir = remote
		if args[0] == "fast-import" {
			cmd.Stdin = strings.NewReader("commit refs/heads/main\ncommitter Test <test@example.com> 1000000000 +0000\ndata 3\none\nM 100644 inline script\ndata 3\nold\n\ncommit refs/heads/main\ncommitter Test <test@example.com> 1000000001 +0000\ndata 3\ntwo\nM 100644 inline script\ndata 3\nnew\n\ndone\n")
		}
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("%v: %s", err, out)
		}
		return strings.TrimSpace(string(out))
	}
	git("init", "--bare")
	git("fast-import")
	sha := git("rev-parse", "main~")
	archive, err := snapshot(context.Background(), t.TempDir(), "file://"+remote, sha, "fixture")
	if err != nil {
		t.Fatal(err)
	}
	data, err := exec.Command("tar", "-xOzf", archive, "script").Output()
	if err != nil || string(data) != "old" {
		t.Fatal("expected the pushed commit, got", string(data), err)
	}
	s := &service{}
	s.sources.Store("once", archive)
	info, err := os.Stat(archive)
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		token  string
		status int
	}{{"wrong", 404}, {"once", 200}, {"once", 404}} {
		r := httptest.NewRequest(http.MethodPost, "/source", nil)
		r.Header.Set("Authorization", "Bearer "+test.token)
		w := httptest.NewRecorder()
		s.source(w, r)
		if w.Code != test.status || (w.Code == 200 && int64(w.Body.Len()) != info.Size()) {
			t.Fatalf("source response %d", w.Code)
		}
	}
}
