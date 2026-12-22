// Celesto CI for a single Entire project.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"sync"
	"time"

	"go.entire.com/entire-sdk-go/plugin"
	bolt "go.etcd.io/bbolt"
)

type service struct {
	app             *plugin.App
	db              *bolt.DB
	origin, project string
	sources         sync.Map
}

type job struct {
	ID, Installation, Core, Repo, Branch, SHA string
	Started, Finished                         time.Time
	Conclusion                                plugin.Conclusion
	Title                                     string
	Attempts                                  int
	RetryAt                                   time.Time
}

var shaPattern = regexp.MustCompile("^[0-9a-f]{40}([0-9a-f]{24})?$")

func required(name string) string {
	value := os.Getenv(name)
	if value == "" {
		log.Fatalf("Set %s before starting the plugin.", name)
	}
	return value
}

func main() {
	origin := required("PLUGIN_ORIGIN")
	u, err := url.Parse(origin)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || origin != "https://"+u.Host {
		log.Fatal("Set PLUGIN_ORIGIN to the public HTTPS origin without a trailing slash.")
	}
	required("CELESTO_API_KEY")
	slug := required("ENTIRE_PLUGIN_SLUG")
	key, err := plugin.ParsePrivateKey([]byte(required("ENTIRE_PRIVATE_KEY")))
	if err != nil {
		log.Fatal("Set ENTIRE_PRIVATE_KEY to the Ed25519 private key in PEM format.")
	}
	os.Unsetenv("ENTIRE_PRIVATE_KEY")
	db, err := bolt.Open(required("PLUGIN_DB"), 0600, nil)
	if err != nil {
		log.Fatal(err)
	}
	defer db.Close()
	s := &service{db: db, origin: origin, project: required("ENTIRE_PROJECT_ID")}
	issuer := "urn:entire:plugin:" + slug
	s.app, err = plugin.New(plugin.Config{
		Slug: slug, Issuer: issuer, Audience: issuer, Signer: key,
		Permissions:     plugin.Permissions{Contents: plugin.Read, Checks: plugin.Write},
		DeliveryJWKSURL: "https://us-east-2.entire-ci-webhooks.entire.io/.well-known/jwks.json",
		ReplayStore:     s,
	})
	if err != nil {
		log.Fatal(err)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	mux.HandleFunc("GET /install", s.install)
	mux.HandleFunc("GET /callback", s.callback)
	mux.Handle("POST /webhook", s.app.WebhookHandler(s.enqueue))
	mux.HandleFunc("POST /source", s.source)
	go s.worker()
	port := os.Getenv("PORT")
	if port == "" {
		port = "8080"
	}
	server := http.Server{Addr: ":" + port, Handler: mux, ReadTimeout: 10 * time.Second, WriteTimeout: 60 * time.Second}
	log.Fatal(server.ListenAndServe())
}

// Remember rejects replayed receipts and webhook JWTs across restarts.
func (s *service) Remember(_ context.Context, key string, until time.Time) (bool, error) {
	fresh := false
	err := s.db.Update(func(tx *bolt.Tx) error {
		b, err := tx.CreateBucketIfNotExists([]byte("replay"))
		if err != nil {
			return err
		}
		now := time.Now()
		c := b.Cursor()
		for k, v := c.First(); k != nil; k, v = c.Next() {
			var expiry time.Time
			if err := expiry.UnmarshalBinary(v); err != nil {
				return err
			}
			if now.After(expiry) {
				if err := c.Delete(); err != nil {
					return err
				}
			}
		}
		if b.Get([]byte(key)) != nil {
			return nil
		}
		fresh = true
		expiry, err := until.MarshalBinary()
		if err != nil {
			return err
		}
		return b.Put([]byte(key), expiry)
	})
	return fresh, err
}

func (s *service) install(w http.ResponseWriter, r *http.Request) {
	state := plugin.NewState()
	link, err := s.app.InstallURL(s.origin+"/callback", state)
	if err != nil {
		http.Error(w, "Cannot start installation.", 500)
		return
	}
	http.SetCookie(w, &http.Cookie{Name: "__Host-install", Value: state, Path: "/", Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode, MaxAge: 600})
	http.Redirect(w, r, link, http.StatusFound)
}

func (s *service) callback(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Referrer-Policy", "no-referrer")
	cookie, err := r.Cookie("__Host-install")
	if err != nil || cookie.Value == "" {
		http.Error(w, "Start again at /install.", 400)
		return
	}
	cookie.Path = "/"
	cookie.Secure = true
	cookie.MaxAge = -1
	http.SetCookie(w, cookie)
	receipt, err := s.app.AcceptReceipt(r.Context(), r.URL.Query(), cookie.Value)
	if err != nil || receipt.ProjectID != s.project {
		http.Error(w, "Installation could not be verified for this project.", 403)
		return
	}
	err = s.db.Update(func(tx *bolt.Tx) error {
		b, err := tx.CreateBucketIfNotExists([]byte("installs"))
		if err != nil {
			return err
		}
		return b.Put([]byte(receipt.InstallationID), []byte(receipt.ProjectID))
	})
	if err != nil {
		http.Error(w, "Storage unavailable. Restart at /install.", 503)
		return
	}
	w.Write([]byte("Celesto CI installed. Push a branch containing .celesto/ci.sh to run a check."))
}

func (s *service) enqueue(_ context.Context, d *plugin.Delivery) error {
	if d.Event.Type != "ref.created" && d.Event.Type != "ref.updated" {
		return nil
	}
	change, err := d.Event.RefChange()
	if err != nil {
		return err
	}
	branch, ok := change.Branch()
	if !ok || branch == "" || plugin.IsZeroSHA(change.After) {
		return nil
	}
	if !shaPattern.MatchString(change.After) || change.Repository.ID == "" {
		return errors.New("invalid ref event")
	}
	j := job{
		ID: d.ID, Installation: d.InstallationID, Core: d.CoreURL,
		Repo: change.Repository.ID, Branch: branch, SHA: change.After,
	}
	return s.db.Update(func(tx *bolt.Tx) error {
		installs := tx.Bucket([]byte("installs"))
		if installs == nil || string(installs.Get([]byte(j.Installation))) != s.project {
			return nil
		}
		seen, err := tx.CreateBucketIfNotExists([]byte("deliveries"))
		if err != nil {
			return err
		}
		if seen.Get([]byte(j.ID)) != nil {
			return nil
		}
		if err := seen.Put([]byte(j.ID), []byte{1}); err != nil {
			return err
		}
		return save(tx, j)
	})
}

func save(tx *bolt.Tx, j job) error {
	b, err := tx.CreateBucketIfNotExists([]byte("jobs"))
	if err != nil {
		return err
	}
	data, err := json.Marshal(j)
	if err != nil {
		return err
	}
	return b.Put([]byte(j.ID), data)
}
