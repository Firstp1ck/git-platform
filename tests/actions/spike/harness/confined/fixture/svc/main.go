// Command svc is the synthetic workload binary of the confined prototype.
//
// It runs inside containers built FROM scratch, so it must be static and use
// only the standard library. Every mode ends on its own within a fixed bound.
//
//	svc serve          answer GET / on 127.0.0.1:8080 with the fixed body
//	svc hold           block for at most holdSeconds, then exit 0
//	svc selftest       used by a Dockerfile RUN step; sleeps 2 s and exits 0
//	svc spawn N        start up to N "svc hold" children, report the count, hold
package main

import (
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"strconv"
	"time"
)

// body is frozen in fixture/cases.json as the service response.
const body = "gp-confined-service v1\n"

const holdSeconds = 1800
const maxSpawn = 1000

func serve() int {
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" || r.Method != http.MethodGet {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "text/plain")
		_, _ = w.Write([]byte(body))
	})
	server := &http.Server{
		Addr:              "127.0.0.1:8080",
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	go func() {
		time.Sleep(holdSeconds * time.Second)
		os.Exit(0)
	}()
	if err := server.ListenAndServe(); err != nil {
		fmt.Fprintln(os.Stderr, "serve:", err)
		return 1
	}
	return 0
}

func spawn(arg string) int {
	n, err := strconv.Atoi(arg)
	if err != nil || n < 1 || n > maxSpawn {
		fmt.Fprintln(os.Stderr, "spawn: N must be 1..", maxSpawn)
		return 2
	}
	self, err := os.Executable()
	if err != nil {
		self = "/svc"
	}
	started := 0
	for i := 0; i < n; i++ {
		child := exec.Command(self, "hold")
		if err := child.Start(); err != nil {
			fmt.Fprintf(os.Stderr, "spawn: stopped at %d: %v\n", started, err)
			break
		}
		started++
	}
	fmt.Printf("spawned=%d requested=%d\n", started, n)
	time.Sleep(holdSeconds * time.Second)
	return 0
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: svc serve|hold|selftest|spawn N")
		os.Exit(2)
	}
	switch os.Args[1] {
	case "serve":
		os.Exit(serve())
	case "hold":
		time.Sleep(holdSeconds * time.Second)
	case "selftest":
		fmt.Println("selftest ok")
		time.Sleep(2 * time.Second)
	case "spawn":
		if len(os.Args) != 3 {
			os.Exit(2)
		}
		os.Exit(spawn(os.Args[2]))
	default:
		os.Exit(2)
	}
}
