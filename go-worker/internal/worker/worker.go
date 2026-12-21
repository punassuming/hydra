// Package worker implements the main worker loop that registers with Redis
// and listens for jobs dispatched by the scheduler.
package worker

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"log"
	"math"
	"net"
	"os"
	"os/user"
	"regexp"
	"runtime"
	"runtime/debug"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"

	"github.com/punassuming/hydra/go-worker/internal/config"
	"github.com/punassuming/hydra/go-worker/internal/executor"
)

// workerProtocolVersion identifies the Redis registration/heartbeat/dispatch
// protocol both worker flavors (Python and Go) speak, so a human can see
// version skew at a glance on the workers list — not a dispatch-time gate.
// Keep in sync with worker/worker.py's WORKER_PROTOCOL_VERSION.
const workerProtocolVersion = "1.2"

// execJob is executor.Execute by default; overridable in tests so a panic
// deep in job execution can be simulated deterministically without needing
// a real crafted panic path through the executor package.
var execJob = executor.Execute

// Start registers the worker in Redis, starts the heartbeat and kill
// listener goroutines, and begins the job polling loop.
// It blocks until ctx is cancelled.
func Start(ctx context.Context, cfg *config.Config, rdb *redis.Client) error {
	if err := register(ctx, cfg, rdb); err != nil {
		return fmt.Errorf("worker registration failed: %w", err)
	}

	log.Printf("[worker] %s registered on domain %q (state=%s, concurrency=%d)",
		cfg.WorkerID, cfg.Domain, cfg.InitialState, cfg.MaxConcurrency)

	w := &workerState{
		cfg:       cfg,
		rdb:       rdb,
		activeIDs: make(map[string]struct{}),
		killChans: make(map[string]context.CancelFunc),
	}

	// SIGTERM cancels ctx, which stops the poll loop from accepting new work.
	// Heartbeats, the kill listener and in-flight jobs run on workCtx instead
	// so a graceful shutdown can let running jobs finish (see drain) rather
	// than killing them and failing to publish their run_end events.
	workCtx, cancelWork := context.WithCancel(context.WithoutCancel(ctx))
	defer cancelWork()
	w.workCtx = workCtx

	// Start supervised background goroutines.
	supervise(workCtx, "heartbeat", w.heartbeatLoop)
	supervise(workCtx, "kill-listener", w.killListener)

	queueKey := fmt.Sprintf("job_queue:%s:%s", cfg.Domain, cfg.WorkerID)

	log.Printf("[worker] %s starting with max_concurrency=%d", cfg.WorkerID, cfg.MaxConcurrency)
	err := w.pollLoop(ctx, queueKey)
	// Tell the scheduler to dispatch nothing more here while in-flight jobs
	// drain. Envelopes already queued for this worker go back to the pending
	// queue through the scheduler's failover once the heartbeat stops.
	w.rdb.HSet(workCtx, fmt.Sprintf("workers:%s:%s", cfg.Domain, cfg.WorkerID), "state", "draining")
	w.drain(shutdownGrace())
	return err
}

// shutdownCompletionReason is the run_end completion_reason for a job killed
// because the grace period ran out; it is a plain failure, so the job's
// retry policy decides whether it runs again. Matches worker/worker.py.
const shutdownCompletionReason = "worker shutdown: grace period expired"

const (
	defaultShutdownGrace = 25 * time.Second
	forcedCancelWait     = 10 * time.Second
)

// Package vars so tests can shorten them.
var (
	drainForcedCancelWait = forcedCancelWait
	superviseRestartDelay = 2 * time.Second
)

// shutdownGrace is how long in-flight jobs may keep running after SIGTERM
// before they are cancelled. Keep it below the pod/container stop timeout
// (Kubernetes terminationGracePeriodSeconds, docker stop -t).
func shutdownGrace() time.Duration {
	if v := strings.TrimSpace(os.Getenv("WORKER_SHUTDOWN_GRACE_SECONDS")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n >= 0 {
			return time.Duration(n) * time.Second
		}
	}
	return defaultShutdownGrace
}

const defaultMaxLogBytes = 4 * 1024 * 1024

// maxLogBytes is the most bytes of each output stream a run_end carries
// (HYDRA_MAX_LOG_BYTES, default 4 MiB); the scheduler stores the rest of a
// long log outside the run document.
func maxLogBytes() int {
	if v := strings.TrimSpace(os.Getenv("HYDRA_MAX_LOG_BYTES")); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 {
			return n
		}
	}
	return defaultMaxLogBytes
}

// clipOutput keeps the first and last limit/2 bytes of text with a marker
// for what was left out. The cut points are moved back to rune boundaries.
func clipOutput(text string, limit int) (string, bool) {
	if len(text) <= limit {
		return text, false
	}
	half := limit / 2
	if half < 1 {
		half = 1
	}
	headEnd := half
	for headEnd > 0 && !utf8.RuneStart(text[headEnd]) {
		headEnd--
	}
	tailStart := len(text) - half
	for tailStart < len(text) && !utf8.RuneStart(text[tailStart]) {
		tailStart++
	}
	omitted := tailStart - headEnd
	return fmt.Sprintf("%s\n[hydra] ... %d bytes omitted by the worker (HYDRA_MAX_LOG_BYTES) ...\n%s", text[:headEnd], omitted, text[tailStart:]), true
}

// supervise runs fn in a goroutine and restarts it if it panics or returns
// while ctx is still live. A panic in the heartbeat or kill listener would
// otherwise either kill the whole process or silently leave the worker
// looking offline / unable to cancel jobs.
func supervise(ctx context.Context, name string, fn func(context.Context)) {
	go func() {
		for {
			func() {
				defer func() {
					if r := recover(); r != nil {
						log.Printf("[worker] %s goroutine panicked: %v\n%s", name, r, debug.Stack())
					}
				}()
				fn(ctx)
			}()
			if ctx.Err() != nil {
				return
			}
			log.Printf("[worker] %s goroutine exited unexpectedly; restarting in %s", name, superviseRestartDelay)
			select {
			case <-ctx.Done():
				return
			case <-time.After(superviseRestartDelay):
			}
		}
	}()
}

// drain waits for in-flight jobs. After the grace period it cancels them
// individually (the work context stays live so each still publishes its
// run_end), then waits a bounded time for them to finish.
func (w *workerState) drain(grace time.Duration) {
	done := make(chan struct{})
	go func() {
		w.jobs.Wait()
		close(done)
	}()
	select {
	case <-done:
		return
	default:
	}
	log.Printf("[worker] shutting down; waiting up to %s for in-flight jobs", grace)
	select {
	case <-done:
		log.Printf("[worker] in-flight jobs finished")
		return
	case <-time.After(grace):
	}
	log.Printf("[worker] grace period expired; cancelling in-flight jobs")
	w.shutdownKilled.Store(true)
	w.cancelAllJobs()
	select {
	case <-done:
	case <-time.After(drainForcedCancelWait):
		log.Printf("[worker] jobs still running after forced cancel; exiting anyway")
	}
}

func (w *workerState) cancelAllJobs() {
	w.killMu.Lock()
	defer w.killMu.Unlock()
	for _, cancel := range w.killChans {
		cancel()
	}
}

// jobBaseCtx is the context jobs run under: workCtx when started via Start,
// otherwise the caller's ctx (tests that drive pollLoop/runJob directly).
func (w *workerState) jobBaseCtx(ctx context.Context) context.Context {
	if w.workCtx != nil {
		return w.workCtx
	}
	return ctx
}

// workerState holds the mutable runtime state shared between goroutines.
type workerState struct {
	cfg *config.Config
	rdb *redis.Client

	mu        sync.Mutex
	activeIDs map[string]struct{} // run_id -> struct{}: two runs of one job are tracked apart
	running   int32               // atomic running count

	killMu    sync.Mutex
	killChans map[string]context.CancelFunc // run_id -> cancel

	workCtx context.Context // not cancelled by SIGTERM; see Start
	jobs    sync.WaitGroup  // in-flight runJob goroutines

	shutdownKilled atomic.Bool // set when drain cancels jobs after the grace period
}

// ---------------------------------------------------------------------------
// Registration
// ---------------------------------------------------------------------------

// register writes the full worker metadata hash into Redis, matching the
// Python worker's register_worker().
func register(ctx context.Context, cfg *config.Config, rdb *redis.Client) error {
	key := fmt.Sprintf("workers:%s:%s", cfg.Domain, cfg.WorkerID)
	isRestart := rdb.Exists(ctx, key).Val() > 0

	hostname, _ := os.Hostname()
	ipAddr := resolveIP(hostname)
	subnet := ""
	if ipAddr != "" {
		parts := strings.Split(ipAddr, ".")
		if len(parts) >= 3 {
			subnet = strings.Join(parts[:3], ".")
		}
	}
	runUser := ""
	if u, err := user.Current(); err == nil {
		runUser = u.Username
	}
	tokenHash := fmt.Sprintf("%x", sha256.Sum256([]byte(cfg.DomainToken)))

	shells := executor.DetectShells()
	capabilities := executor.DetectCapabilities()

	fields := map[string]interface{}{
		"worker_id":               cfg.WorkerID,
		"os":                      runtime.GOOS,
		"domain":                  cfg.Domain,
		"tags":                    strings.Join(cfg.Tags, ","),
		"allowed_users":           strings.Join(cfg.AllowedUsers, ","),
		"max_concurrency":         cfg.MaxConcurrency,
		"current_running":         0,
		"status":                  "online",
		"state":                   cfg.InitialState,
		"cpu_count":               runtime.NumCPU(),
		"go_version":              runtime.Version(),
		"cwd":                     mustGetwd(),
		"hostname":                hostname,
		"ip":                      ipAddr,
		"subnet":                  subnet,
		"deployment_type":         cfg.DeploymentType,
		"run_user":                runUser,
		"shells":                  strings.Join(shells, ","),
		"capabilities":            strings.Join(capabilities, ","),
		"domain_token_hash":       tokenHash,
		"worker_protocol_version": workerProtocolVersion,
	}
	if err := rdb.HSet(ctx, key, fields).Err(); err != nil {
		return err
	}

	opType := "start"
	msg := "Worker process registered"
	if isRestart {
		opType = "restart"
		msg = "Worker process restarted and re-registered"
	}
	appendWorkerOp(ctx, rdb, cfg.Domain, cfg.WorkerID, opType, msg, map[string]interface{}{
		"max_concurrency": cfg.MaxConcurrency,
		"state":           cfg.InitialState,
		"hostname":        hostname,
		"run_user":        runUser,
		"pid":             os.Getpid(),
	})
	return nil
}

func ensureRegistration(ctx context.Context, cfg *config.Config, rdb *redis.Client) error {
	key := fmt.Sprintf("workers:%s:%s", cfg.Domain, cfg.WorkerID)
	exists, err := rdb.HExists(ctx, key, "domain_token_hash").Result()
	if err != nil {
		return err
	}
	if exists {
		return nil
	}
	return register(ctx, cfg, rdb)
}

// ---------------------------------------------------------------------------
// Heartbeat
// ---------------------------------------------------------------------------

func (w *workerState) heartbeatLoop(ctx context.Context) {
	const interval = 2 * time.Second
	sampleInterval := w.cfg.MetricsSampleSeconds
	// Ensure sample interval is never less than the heartbeat interval.
	if sampleInterval < interval.Seconds() {
		sampleInterval = interval.Seconds()
	}
	windowSec := w.cfg.MetricsWindowSeconds
	maxSamples := windowSec / int(sampleInterval)
	if maxSamples < 1 {
		maxSamples = 1
	}

	ticker := time.NewTicker(interval)
	defer ticker.Stop()

	var lastSampleAt float64

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}

		now := float64(time.Now().UnixMilli()) / 1000.0

		// Update heartbeat sorted set.
		w.rdb.ZAdd(ctx, fmt.Sprintf("worker_heartbeats:%s", w.cfg.Domain), redis.Z{
			Score:  now,
			Member: w.cfg.WorkerID,
		})
		if err := ensureRegistration(ctx, w.cfg, w.rdb); err != nil {
			fmt.Printf("Worker registration refresh failed for %s: %v\n", w.cfg.WorkerID, err)
		}

		// Sync current_running + update each run's job_running heartbeat (keyed by run id).
		activeRuns := w.getActiveRunIDs()
		workerKey := fmt.Sprintf("workers:%s:%s", w.cfg.Domain, w.cfg.WorkerID)
		w.rdb.HSet(ctx, workerKey, "current_running", len(activeRuns))
		for _, runID := range activeRuns {
			w.rdb.HSet(ctx, runningKey(w.cfg.Domain, runID), map[string]interface{}{
				"worker_id": w.cfg.WorkerID,
				"heartbeat": now,
			})
		}

		// Periodic metrics sampling.
		if now-lastSampleAt >= sampleInterval {
			metrics := collectMetrics()
			metrics["ts"] = now
			historyKey := fmt.Sprintf("worker_metrics:%s:%s:history", w.cfg.Domain, w.cfg.WorkerID)
			data, _ := json.Marshal(metrics)
			w.rdb.RPush(ctx, historyKey, string(data))
			w.rdb.LTrim(ctx, historyKey, int64(-maxSamples), -1)
			expiry := windowSec * 2
			if expiry < 3600 {
				expiry = 3600
			}
			w.rdb.Expire(ctx, historyKey, time.Duration(expiry)*time.Second)

			w.rdb.HSet(ctx, workerKey, map[string]interface{}{
				"process_count": metrics["process_count"],
				"memory_rss_mb": metrics["memory_rss_mb"],
				"metrics_ts":    now,
			})
			lastSampleAt = now
		}

		// Runs every tick regardless of the Redis calls above — proves the
		// loop goroutine is alive. Mirrors worker/utils/heartbeat.py's
		// _touch_heartbeat_file() in the Python worker.
		touchHeartbeatFile()
	}
}

const defaultHeartbeatFile = "/tmp/hydra_worker_heartbeat"

func heartbeatFilePath() string {
	if p := strings.TrimSpace(os.Getenv("WORKER_HEARTBEAT_FILE")); p != "" {
		return p
	}
	return defaultHeartbeatFile
}

// touchHeartbeatFile updates the local liveness file read by the container
// HEALTHCHECK / Kubernetes livenessProbe. It is intentionally independent of
// Redis reachability (which the heartbeat loop already tolerates) — a
// narrow "is this goroutine hung" signal, not a readiness check. Best-effort:
// a write failure must never take down the worker.
func touchHeartbeatFile() {
	_ = os.WriteFile(heartbeatFilePath(), []byte(strconv.FormatInt(time.Now().Unix(), 10)), 0o644)
}

// ---------------------------------------------------------------------------
// Kill listener
// ---------------------------------------------------------------------------

func (w *workerState) killListener(ctx context.Context) {
	pubsub := w.rdb.Subscribe(ctx, fmt.Sprintf("job_kill:%s", w.cfg.Domain))
	defer pubsub.Close()
	ch := pubsub.Channel()
	for {
		select {
		case <-ctx.Done():
			return
		case msg, ok := <-ch:
			if !ok {
				return
			}
			runID := strings.TrimSpace(msg.Payload)
			if runID == "" {
				continue
			}
			w.killMu.Lock()
			cancel, exists := w.killChans[runID]
			w.killMu.Unlock()
			if exists {
				log.Printf("[worker] killing run %s", runID)
				cancel()
			}
		}
	}
}

// ---------------------------------------------------------------------------
// Poll loop + job dispatch
// ---------------------------------------------------------------------------

// blpopBackoffInitial/blpopBackoffMax mirror the Python worker's kill-listener
// reconnect backoff (worker/worker.py's _BACKOFF_INITIAL/_BACKOFF_MAX: 2s,
// doubling up to 60s) rather than the previous fixed 1s retry, so a
// persistent Redis outage doesn't spam BLPOP calls once per second.
const (
	blpopBackoffInitial = 2 * time.Second
	blpopBackoffMax     = 60 * time.Second
)

// nextBLPOPBackoff doubles prev up to blpopBackoffMax; prev <= 0 (the reset
// state after any successful BLPOP) returns the floor.
func nextBLPOPBackoff(prev time.Duration) time.Duration {
	if prev <= 0 {
		return blpopBackoffInitial
	}
	next := prev * 2
	if next > blpopBackoffMax {
		return blpopBackoffMax
	}
	return next
}

func (w *workerState) pollLoop(ctx context.Context, queueKey string) error {
	// Semaphore for concurrency control.
	sem := make(chan struct{}, w.cfg.MaxConcurrency)

	log.Printf("[worker] listening on queue %q", queueKey)
	var blpopBackoff time.Duration
	for {
		select {
		case <-ctx.Done():
			log.Printf("[worker] shutting down")
			return nil
		default:
		}

		result, err := w.rdb.BLPop(ctx, 2*time.Second, queueKey).Result()
		if err == redis.Nil {
			blpopBackoff = 0
			continue
		}
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			blpopBackoff = nextBLPOPBackoff(blpopBackoff)
			log.Printf("[worker] BLPOP error: %v; retrying in %s", err, blpopBackoff)
			timer := time.NewTimer(blpopBackoff)
			select {
			case <-ctx.Done():
				timer.Stop()
				log.Printf("[worker] shutting down")
				return nil
			case <-timer.C:
			}
			continue
		}
		blpopBackoff = 0
		if len(result) < 2 {
			continue
		}

		var env executor.JobEnvelope
		if err := json.Unmarshal([]byte(result[1]), &env); err != nil {
			w.deadLetter(ctx, result[1], err)
			continue
		}

		runCtx := w.jobBaseCtx(ctx)
		if env.Job.BypassConcurrency {
			w.jobs.Add(1)
			go func() {
				defer w.jobs.Done()
				w.runJob(runCtx, &env)
			}()
		} else {
			select {
			case sem <- struct{}{}:
			case <-ctx.Done():
				// Shutting down while at capacity: hand the already-popped
				// envelope back so it isn't lost.
				w.rdb.LPush(context.WithoutCancel(ctx), queueKey, result[1])
				log.Printf("[worker] shutting down")
				return nil
			}
			w.jobs.Add(1)
			go func() {
				defer w.jobs.Done()
				defer func() { <-sem }()
				w.runJob(runCtx, &env)
			}()
		}
	}
}

// deadLetterTTL is how long job_queue:{domain}:dead_letter keeps envelopes
// the worker could not read (same as the Python worker).
const deadLetterTTL = 7 * 24 * time.Hour

// deadLetter handles an envelope the worker could not decode. It is moved to
// job_queue:{domain}:dead_letter, like the Python worker does, so it can be
// looked at. When the run id can still be read, a failed run_end is published
// as well, so the run ends at once with the reason instead of waiting in
// "dispatched" until the scheduler's reconcile returns it to pending (where
// the same envelope would fail the same way again). The job's own retry
// policy then decides what happens next.
func (w *workerState) deadLetter(ctx context.Context, raw string, decodeErr error) {
	bg := context.WithoutCancel(ctx)
	key := fmt.Sprintf("job_queue:%s:dead_letter", w.cfg.Domain)
	w.rdb.RPush(bg, key, raw)
	w.rdb.Expire(bg, key, deadLetterTTL)
	log.Printf("[worker] could not read a job envelope (%v); moved it to %s", decodeErr, key)

	event, ok := unreadableEnvelopeRunEnd(raw, decodeErr, w.cfg.Domain, w.cfg.WorkerID, time.Now())
	if !ok {
		return
	}
	w.publishRunEvent(bg, event)
	appendWorkerOp(bg, w.rdb, w.cfg.Domain, w.cfg.WorkerID, "run_result",
		fmt.Sprintf("Run %s failed: the worker could not read its envelope", event["run_id"]),
		map[string]interface{}{
			"run_id":            event["run_id"],
			"job_id":            event["job_id"],
			"status":            "failed",
			"completion_reason": event["completion_reason"],
		})
}

// unreadableEnvelopeRunEnd builds the failed run_end for an envelope that did
// not decode into executor.JobEnvelope, reading only the ids loosely. It
// returns false when no run id can be read (not JSON, or no run_id field),
// since the scheduler can't match a run_end without one.
func unreadableEnvelopeRunEnd(raw string, decodeErr error, domain, workerID string, now time.Time) (map[string]interface{}, bool) {
	var loose map[string]interface{}
	if json.Unmarshal([]byte(raw), &loose) != nil {
		return nil, false
	}
	runID, _ := loose["run_id"].(string)
	runID = strings.TrimSpace(runID)
	if runID == "" {
		return nil, false
	}
	jobID, _ := loose["job_id"].(string)
	dispatchGeneration, _ := loose["dispatch_generation"].(string)
	user := ""
	if job, ok := loose["job"].(map[string]interface{}); ok {
		if jobID == "" {
			jobID, _ = job["_id"].(string)
		}
		user, _ = job["user"].(string)
	}
	retryAttempt := 0
	if v, ok := loose["retry_attempt"].(float64); ok {
		retryAttempt = int(v)
	}
	reason := fmt.Sprintf("worker could not read the job envelope: %v", decodeErr)
	ts := float64(now.UnixMilli()) / 1000.0
	return map[string]interface{}{
		"type":                "run_end",
		"run_id":              runID,
		"dispatch_generation": dispatchGeneration,
		"job_id":              jobID,
		"user":                user,
		"domain":              domain,
		"worker_id":           workerID,
		"status":              "failed",
		"returncode":          1,
		"stdout":              "",
		"stderr":              "[hydra] " + reason + "\n",
		"output_truncated":    false,
		"attempt":             0,
		"completion_reason":   reason,
		"start_ts":            ts,
		"end_ts":              ts,
		"retry_attempt":       retryAttempt,
	}, true
}

// ---------------------------------------------------------------------------
// Job execution
// ---------------------------------------------------------------------------

// runIDFor is the id a run is reported under. The scheduler records every
// run before dispatching it and sends its id (worker protocol 1.1); an
// envelope from an older scheduler has none, so one is made up.
// runningKey is the hash a running run heart-beats into. Keyed by run id (it was the job id before 0.6), with
// the job id as a field, so two runs of one job never share it.
func runningKey(domain, runID string) string {
	return fmt.Sprintf("job_running:%s:%s", domain, runID)
}

func runIDFor(env *executor.JobEnvelope) string {
	if env.RunID != "" {
		return env.RunID
	}
	return uuid.New().String()
}

func (w *workerState) runJob(ctx context.Context, env *executor.JobEnvelope) {
	jobID := env.JobID
	if jobID == "" {
		jobID = env.Job.ID
	}
	if jobID == "" {
		log.Printf("[worker] skipping envelope with no job_id")
		return
	}

	if env.Job.ExecutionMode != "" && env.Job.ExecutionMode != "trusted" {
		w.publishRunEvent(ctx, map[string]interface{}{
			"type": "run_end", "dispatch_generation": env.DispatchGeneration,
			"run_id": env.RunID, "job_id": jobID, "worker_id": w.cfg.WorkerID, "domain": w.cfg.Domain,
			"status": "failed", "returncode": 126, "completion_reason": "unsupported execution mode on Go worker",
			"end_ts": float64(time.Now().UnixMilli()) / 1000.0,
		})
		return
	}

	// Track the run (by run id, so overlapping runs of one job don't share state). Its job_running hash is
	// written before it joins worker_running_set, so failover always finds the hash for a member.
	runID := runIDFor(env)
	retriesRemaining := env.Job.Retries
	retryAttempt := env.RetryAttempt
	startedTS := float64(time.Now().UnixMilli()) / 1000.0
	slot := int(atomic.AddInt32(&w.running, 1)) - 1
	w.mu.Lock()
	w.activeIDs[runID] = struct{}{}
	w.mu.Unlock()
	w.rdb.HSet(ctx, runningKey(w.cfg.Domain, runID), map[string]interface{}{
		"worker_id": w.cfg.WorkerID,
		"heartbeat": startedTS,
		// Immutable: the heartbeat tick overwrites "heartbeat" every ~2s, so
		// the scheduler's timeout backstop needs this.
		"started_ts": startedTS,
		"user":       env.Job.User,
		"domain":     w.cfg.Domain,
		"run_id":     runID,
		"job_id":     jobID,
		// Lets the scheduler's failover apply the job's retry policy (with
		// the right attempt count) if this worker dies mid-run.
		"retry_attempt":       retryAttempt,
		"dispatch_generation": env.DispatchGeneration,
	})
	w.rdb.SAdd(ctx, fmt.Sprintf("worker_running_set:%s:%s", w.cfg.Domain, w.cfg.WorkerID), runID)
	w.rdb.HIncrBy(ctx, fmt.Sprintf("workers:%s:%s", w.cfg.Domain, w.cfg.WorkerID), "current_running", 1)

	var queueLatencyMs *float64
	if env.EnqueuedTS > 0 {
		lat := (startedTS - env.EnqueuedTS) * 1000.0
		if lat < 0 {
			lat = 0
		}
		queueLatencyMs = &lat
	}

	// A panic anywhere below (source fetch, executor dispatch, completion
	// evaluation) must not take down the whole worker process — unlike the
	// Python worker, where an unhandled exception in one job's thread never
	// crashes the process, a Go panic otherwise propagates and kills every
	// other job this worker is running. Recover, log, and mark this run
	// failed instead. Registered before the cleanup defer below so it runs
	// last during unwind (LIFO) — cleanup still happens first either way.
	defer func() {
		r := recover()
		if r == nil {
			return
		}
		log.Printf("[worker] job %s (run %s) panicked: %v\n%s", jobID, runID, r, debug.Stack())
		endTS := float64(time.Now().UnixMilli()) / 1000.0
		w.publishRunEvent(ctx, map[string]interface{}{
			"type":                "run_end",
			"dispatch_generation": env.DispatchGeneration,
			"run_id":              runID,
			"job_id":              jobID,
			"user":                env.Job.User,
			"domain":              w.cfg.Domain,
			"worker_id":           w.cfg.WorkerID,
			"status":              "failed",
			"returncode":          1,
			"stderr":              fmt.Sprintf("worker panic: %v", r),
			"attempt":             1,
			"completion_reason":   "worker panicked during execution",
			"slot":                slot,
			"retries_remaining":   retriesRemaining,
			"retry_attempt":       retryAttempt,
			"queue_latency_ms":    queueLatencyMs,
			"bypass_concurrency":  env.Job.BypassConcurrency,
			"start_ts":            startedTS,
			"scheduled_ts":        orDefault(env.DispatchTS, startedTS),
			"end_ts":              endTS,
			"total_run_ms":        round2((endTS - startedTS) * 1000),
		})
		appendWorkerOp(ctx, w.rdb, w.cfg.Domain, w.cfg.WorkerID, "run_result",
			fmt.Sprintf("Job %s panicked during execution", jobID),
			map[string]interface{}{"run_id": runID, "job_id": jobID, "status": "failed"})
	}()

	// Register a cancel context for kill support.
	jobCtx, jobCancel := context.WithCancel(ctx)
	w.killMu.Lock()
	w.killChans[runID] = jobCancel
	w.killMu.Unlock()

	defer func() {
		jobCancel()
		w.killMu.Lock()
		delete(w.killChans, runID)
		w.killMu.Unlock()
		w.rdb.SRem(ctx, fmt.Sprintf("worker_running_set:%s:%s", w.cfg.Domain, w.cfg.WorkerID), runID)
		w.rdb.Del(ctx, runningKey(w.cfg.Domain, runID))
		w.rdb.HIncrBy(ctx, fmt.Sprintf("workers:%s:%s", w.cfg.Domain, w.cfg.WorkerID), "current_running", -1)
		atomic.AddInt32(&w.running, -1)
		w.mu.Lock()
		delete(w.activeIDs, runID)
		w.mu.Unlock()
	}()

	scheduleMode := "immediate"
	var scheduleTick *string
	if env.Job.Schedule != nil {
		if env.Job.Schedule.Mode != "" {
			scheduleMode = env.Job.Schedule.Mode
		}
		scheduleTick = env.Job.Schedule.NextRunAt
	}
	execType := env.Job.Executor.Type
	if execType == "" {
		execType = "shell"
	}

	// Publish run_start event.
	w.publishRunEvent(ctx, map[string]interface{}{
		"type":                "run_start",
		"dispatch_generation": env.DispatchGeneration,
		"run_id":              runID,
		"job_id":              jobID,
		"user":                env.Job.User,
		"domain":              w.cfg.Domain,
		"worker_id":           w.cfg.WorkerID,
		"start_ts":            startedTS,
		"scheduled_ts":        orDefault(env.DispatchTS, startedTS),
		"slot":                slot,
		"attempt":             1,
		"retries_remaining":   retriesRemaining,
		"schedule_tick":       scheduleTick,
		"schedule_mode":       scheduleMode,
		"executor_type":       execType,
		"queue_latency_ms":    queueLatencyMs,
		"bypass_concurrency":  env.Job.BypassConcurrency,
	})

	appendWorkerOp(ctx, w.rdb, w.cfg.Domain, w.cfg.WorkerID, "run_exec",
		fmt.Sprintf("Executing job %s", jobID),
		map[string]interface{}{"run_id": runID, "job_id": jobID, "slot": slot})

	// Log streaming callback.
	streamLog := func(stream, chunk string) {
		if chunk == "" {
			return
		}
		payload := map[string]interface{}{
			"run_id":    runID,
			"job_id":    jobID,
			"worker_id": w.cfg.WorkerID,
			"domain":    w.cfg.Domain,
			"ts":        float64(time.Now().UnixMilli()) / 1000.0,
			"text":      chunk + "\n",
			"stream":    stream,
		}
		data, _ := json.Marshal(payload)
		channel := fmt.Sprintf("log_stream:%s:%s", w.cfg.Domain, runID)
		historyKey := channel + ":history"
		w.rdb.RPush(ctx, historyKey, string(data))
		w.rdb.LTrim(ctx, historyKey, -400, -1)
		w.rdb.Publish(ctx, channel, string(data))
		w.rdb.Expire(ctx, historyKey, time.Hour)
	}

	const artifactPrefix = "__HYDRA_ARTIFACT__:"

	// handleStdout intercepts artifact emission lines and emits run events,
	// passing all other lines through to the normal log stream.
	handleStdout := func(line string) {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, artifactPrefix) {
			rawJSON := strings.TrimSpace(trimmed[len(artifactPrefix):])
			var parsed map[string]interface{}
			if err := json.Unmarshal([]byte(rawJSON), &parsed); err == nil {
				artifactName, _ := parsed["name"].(string)
				artifactName = strings.TrimSpace(artifactName)
				if artifactName != "" {
					metadata, _ := parsed["metadata"].(map[string]interface{})
					if metadata == nil {
						metadata = map[string]interface{}{}
					}
					w.publishRunEvent(ctx, map[string]interface{}{
						"type":                "artifact_emitted",
						"worker_id":           w.cfg.WorkerID,
						"dispatch_generation": env.DispatchGeneration,
						"run_id":              runID,
						"job_id":              jobID,
						"domain":              w.cfg.Domain,
						"artifact_name":       artifactName,
						"metadata":            metadata,
					})
					return
				}
			}
			// Malformed artifact line — fall through to normal logging.
		}
		streamLog("stdout", line)
	}

	// Runtime params become environment variables inside executor.Execute
	// (buildEnv), identically for every executor type.

	// Execute with retries.
	attempts := env.Job.Retries + 1
	if attempts < 1 {
		attempts = 1
	}
	var result *executor.ExecResult
	attemptsUsed := 0
	lastReason := ""
	success := false

	for i := 0; i < attempts; i++ {
		runStartTime := time.Now()
		outMatch, errMatch := completionMatchers(env.Job.Completion)
		result = execJob(jobCtx, env,
			func(line string) { outMatch.feed(line); handleStdout(line) },
			func(line string) { errMatch.feed(line); streamLog("stderr", line) },
		)
		attemptsUsed++
		success, lastReason = evaluateCompletionSeen(env.Job.Completion, result, outMatch.snapshot(), errMatch.snapshot())
		if !success {
			// A killed run (kill request or shutdown) is not retried here:
			// jobCtx stays cancelled, so every further attempt would fail at
			// once and its output would replace the real run's in run_end.
			// Matches the Python worker's _should_retry. A timeout is per
			// attempt (inside Execute) and does not cancel jobCtx.
			if jobCtx.Err() != nil {
				break
			}
			continue
		}
		if fileOK, fileReason := evaluateFileCriteria(env.Job.Completion, runStartTime); !fileOK {
			success = false
			lastReason = fileReason
			streamLog("stderr", "[hydra] file validation failed: "+fileReason)
			continue
		}
		break
	}

	status := "success"
	if !success {
		// result.TimedOut is decoupled from ReturnCode on purpose: a command
		// that legitimately exits with the same code a timeout would use
		// must not be misreported as "timed_out" (and thus become eligible
		// for scheduler-level retry of potentially non-idempotent work),
		// mirroring the Python worker's timed_out_holder.
		if result != nil && result.TimedOut {
			status = "timed_out"
		} else {
			status = "failed"
		}
	}
	if !success && w.shutdownKilled.Load() && jobCtx.Err() != nil {
		lastReason = shutdownCompletionReason
	}
	if lastReason == "" {
		lastReason = "criteria not met"
	}

	endTS := float64(time.Now().UnixMilli()) / 1000.0

	// source_fetch_ms is nil (not 0) when no source was fetched, mirroring
	// Python's timings.get(...) returning None in that case, so duration
	// analytics aren't skewed by fake zeros. env_prep_ms is always nil here:
	// only the Python worker prepares a Python environment.
	var sourceFetchMs, envPrepMs interface{}
	if result.SourceFetchMs > 0 {
		sourceFetchMs = round2(result.SourceFetchMs)
	}

	limit := maxLogBytes()
	stdoutSent, stdoutClipped := clipOutput(result.Stdout, limit)
	stderrSent, stderrClipped := clipOutput(result.Stderr, limit)

	// Publish run_end event.
	w.publishRunEvent(ctx, map[string]interface{}{
		"type":                "run_end",
		"dispatch_generation": env.DispatchGeneration,
		"run_id":              runID,
		"job_id":              jobID,
		"user":                env.Job.User,
		"domain":              w.cfg.Domain,
		"worker_id":           w.cfg.WorkerID,
		"status":              status,
		"returncode":          result.ReturnCode,
		"stdout":              stdoutSent,
		"stderr":              stderrSent,
		"output_truncated":    stdoutClipped || stderrClipped,
		"attempt":             attemptsUsed,
		"completion_reason":   lastReason,
		"end_ts":              endTS,
		"slot":                slot,
		"retries_remaining":   retriesRemaining,
		"retry_attempt":       retryAttempt,
		"schedule_tick":       scheduleTick,
		"schedule_mode":       scheduleMode,
		"executor_type":       execType,
		"queue_latency_ms":    queueLatencyMs,
		"bypass_concurrency":  env.Job.BypassConcurrency,
		"start_ts":            startedTS,
		"scheduled_ts":        orDefault(env.DispatchTS, startedTS),
		"total_run_ms":        round2((endTS - startedTS) * 1000),
		"source_fetch_ms":     sourceFetchMs,
		"env_prep_ms":         envPrepMs,
	})

	appendWorkerOp(ctx, w.rdb, w.cfg.Domain, w.cfg.WorkerID, "run_result",
		fmt.Sprintf("Job %s completed with status %s", jobID, status),
		map[string]interface{}{
			"run_id":            runID,
			"job_id":            jobID,
			"status":            status,
			"returncode":        result.ReturnCode,
			"attempt":           attemptsUsed,
			"completion_reason": lastReason,
		})

	switch status {
	case "success":
		log.Printf("[worker] job %s completed successfully", jobID)
	case "timed_out":
		log.Printf("[worker] job %s timed out (rc=%d, reason=%s)", jobID, result.ReturnCode, lastReason)
	default:
		log.Printf("[worker] job %s failed (rc=%d, reason=%s)", jobID, result.ReturnCode, lastReason)
	}
}

// ---------------------------------------------------------------------------
// Completion criteria
// ---------------------------------------------------------------------------

func evaluateCompletion(comp *executor.Completion, r *executor.ExecResult) (bool, string) {
	return evaluateCompletionSeen(comp, r, nil, nil)
}

// omissionLine is the line a worker puts in place of the middle of a long output. Output checks must not match the
// worker's own words, nor text that only spans the cut.
var omissionLine = regexp.MustCompile(`\n\[hydra\] \.\.\. \d+ (?:characters|bytes) omitted by the worker \(HYDRA_MAX_LOG_BYTES\) \.\.\.\n`)

// keptContains reports whether token is in the command's own kept output, looking at the pieces on each side of
// an omission line separately.
func keptContains(text, token string) bool {
	for _, part := range omissionLine.Split(text, -1) {
		if strings.Contains(part, token) {
			return true
		}
	}
	return false
}

// evaluateCompletionSeen checks the criteria; seenOut and seenErr hold the strings a streamMatcher saw in the
// full output, which the kept head and tail of a long output may no longer contain.
func evaluateCompletionSeen(comp *executor.Completion, r *executor.ExecResult, seenOut, seenErr map[string]bool) (bool, string) {
	if comp == nil {
		if r.ReturnCode == 0 {
			return true, "criteria satisfied"
		}
		return false, fmt.Sprintf("exit code %d not in [0]", r.ReturnCode)
	}

	exitCodes := comp.ExitCodes
	if len(exitCodes) == 0 {
		exitCodes = []int{0}
	}
	found := false
	for _, c := range exitCodes {
		if c == r.ReturnCode {
			found = true
			break
		}
	}
	if !found {
		return false, fmt.Sprintf("exit code %d not in %v", r.ReturnCode, exitCodes)
	}

	for _, token := range comp.StdoutContains {
		if !keptContains(r.Stdout, token) && !seenOut[token] {
			return false, fmt.Sprintf("stdout missing '%s'", token)
		}
	}
	for _, token := range comp.StdoutNotContains {
		if token != "" && (keptContains(r.Stdout, token) || seenOut[token]) {
			return false, fmt.Sprintf("stdout found forbidden '%s'", token)
		}
	}
	for _, token := range comp.StderrContains {
		if !keptContains(r.Stderr, token) && !seenErr[token] {
			return false, fmt.Sprintf("stderr missing '%s'", token)
		}
	}
	for _, token := range comp.StderrNotContains {
		if token != "" && (keptContains(r.Stderr, token) || seenErr[token]) {
			return false, fmt.Sprintf("stderr found forbidden '%s'", token)
		}
	}
	return true, "criteria satisfied"
}

// streamMatcher notes which of some strings appear in the lines of a stream, so output criteria hold for the
// whole output even though only its head and tail are kept. Fed from one goroutine (a lineWriter's delivery).
type streamMatcher struct {
	mu      sync.Mutex
	needles []string
	seen    map[string]bool
	carry   string
	keep    int
}

func newStreamMatcher(needles ...[]string) *streamMatcher {
	m := &streamMatcher{seen: map[string]bool{}}
	for _, list := range needles {
		for _, n := range list {
			if n != "" {
				m.needles = append(m.needles, n)
				if len(n)-1 > m.keep {
					m.keep = len(n) - 1
				}
			}
		}
	}
	return m
}

func (m *streamMatcher) feed(line string) {
	if len(m.needles) == 0 {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	window := m.carry + line + "\n"
	for _, n := range m.needles {
		if !m.seen[n] && strings.Contains(window, n) {
			m.seen[n] = true
		}
	}
	if m.keep > 0 && len(window) > m.keep {
		m.carry = window[len(window)-m.keep:]
	} else {
		m.carry = window
	}
}

func (m *streamMatcher) snapshot() map[string]bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make(map[string]bool, len(m.seen))
	for k, v := range m.seen {
		out[k] = v
	}
	return out
}

func completionMatchers(comp *executor.Completion) (*streamMatcher, *streamMatcher) {
	if comp == nil {
		return newStreamMatcher(), newStreamMatcher()
	}
	return newStreamMatcher(comp.StdoutContains, comp.StdoutNotContains),
		newStreamMatcher(comp.StderrContains, comp.StderrNotContains)
}

// evaluateFileCriteria checks file-existence and file-update-time criteria.
func evaluateFileCriteria(comp *executor.Completion, runStartTime time.Time) (bool, string) {
	if comp == nil {
		return true, "file criteria satisfied"
	}
	for _, path := range comp.RequireFileExists {
		if _, err := os.Stat(path); err != nil {
			return false, fmt.Sprintf("required file does not exist: %s", path)
		}
	}
	for _, path := range comp.RequireFileUpdatedSinceStart {
		info, err := os.Stat(path)
		if err != nil {
			return false, fmt.Sprintf("required file does not exist: %s", path)
		}
		if info.ModTime().Before(runStartTime) {
			return false, fmt.Sprintf("required file was not updated since job start: %s", path)
		}
	}
	return true, "file criteria satisfied"
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

func (w *workerState) getActiveRunIDs() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	ids := make([]string, 0, len(w.activeIDs))
	for id := range w.activeIDs {
		ids = append(ids, id)
	}
	return ids
}

func (w *workerState) publishRunEvent(ctx context.Context, event map[string]interface{}) {
	key := fmt.Sprintf("run_events:%s", w.cfg.Domain)
	data, _ := json.Marshal(event)
	// No expiry: an event waits for the scheduler however long it is down.
	w.rdb.RPush(ctx, key, string(data))
}

func appendWorkerOp(ctx context.Context, rdb *redis.Client, domain, workerID, opType, message string, details map[string]interface{}) {
	event := map[string]interface{}{
		"ts":      float64(time.Now().UnixMilli()) / 1000.0,
		"type":    opType,
		"message": message,
		"details": details,
	}
	key := fmt.Sprintf("worker_ops:%s:%s", domain, workerID)
	data, _ := json.Marshal(event)
	rdb.RPush(ctx, key, string(data))
	rdb.LTrim(ctx, key, -1000, -1)
	rdb.Expire(ctx, key, 7*24*time.Hour)
}

func resolveIP(hostname string) string {
	addrs, err := net.LookupHost(hostname)
	if err != nil || len(addrs) == 0 {
		return ""
	}
	return addrs[0]
}

func mustGetwd() string {
	cwd, _ := os.Getwd()
	return cwd
}

func orDefault(v, def float64) float64 {
	if v > 0 {
		return v
	}
	return def
}

// round2 matches Python's round(x, 2) formatting used for the timing fields
// in worker/worker.py's run_end event.
func round2(v float64) float64 {
	return math.Round(v*100) / 100
}
