// Package executor implements the job execution engine for the Go worker,
// supporting shell, external, batch, python, powershell, sql, and http executor types.
package executor

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strings"
	"sync"
	"time"

	"github.com/punassuming/hydra/go-worker/internal/source"
)

// ---------------------------------------------------------------------------
// Data model — matches the JSON envelope dispatched by the scheduler.
// ---------------------------------------------------------------------------

// Schedule holds cron/interval scheduling metadata.
type Schedule struct {
	Mode      string  `json:"mode"`
	NextRunAt *string `json:"next_run_at"`
	Cron      string  `json:"cron,omitempty"`
	Interval  int     `json:"interval,omitempty"`
}

// Completion defines success/failure criteria for a run.
type Completion struct {
	ExitCodes                    []int    `json:"exit_codes"`
	StdoutContains               []string `json:"stdout_contains"`
	StdoutNotContains            []string `json:"stdout_not_contains"`
	StderrContains               []string `json:"stderr_contains"`
	StderrNotContains            []string `json:"stderr_not_contains"`
	RequireFileExists            []string `json:"require_file_exists"`
	RequireFileUpdatedSinceStart []string `json:"require_file_updated_since_start"`
}

// Source describes a git (or other) source to fetch before execution.
type Source struct {
	URL      string `json:"url,omitempty"`
	Ref      string `json:"ref,omitempty"`
	Path     string `json:"path,omitempty"`
	Token    string `json:"token,omitempty"`
	Protocol string `json:"protocol,omitempty"`
	Sparse   bool   `json:"sparse,omitempty"`
}

// ExecutorSpec holds the executor configuration from the job definition.
type ExecutorSpec struct {
	Type        string            `json:"type"`
	Script      string            `json:"script,omitempty"`
	Shell       string            `json:"shell,omitempty"`
	Env         map[string]string `json:"env,omitempty"`
	Workdir     string            `json:"workdir,omitempty"`
	Args        []string          `json:"args,omitempty"`
	Command     string            `json:"command,omitempty"`
	Code        string            `json:"code,omitempty"`
	Interpreter string            `json:"interpreter,omitempty"`
	// SQL executor fields
	Dialect       string `json:"dialect,omitempty"`
	ConnectionURI string `json:"connection_uri,omitempty"`
	Query         string `json:"query,omitempty"`
	Database      string `json:"database,omitempty"`
	MaxRows       int    `json:"max_rows,omitempty"`
	Autocommit    *bool  `json:"autocommit,omitempty"`
	// HTTP executor fields
	Method         string            `json:"method,omitempty"`
	URL            string            `json:"url,omitempty"`
	Headers        map[string]string `json:"headers,omitempty"`
	Body           string            `json:"body,omitempty"`
	ExpectedStatus []int             `json:"expected_status,omitempty"`
	TimeoutSeconds int               `json:"timeout_seconds,omitempty"`
	// Impersonation / Kerberos
	ImpersonateUser string            `json:"impersonate_user,omitempty"`
	Kerberos        map[string]string `json:"kerberos,omitempty"`
	// Sensor executor fields
	SensorType          string `json:"sensor_type,omitempty"`
	Target              string `json:"target,omitempty"`
	PollIntervalSeconds int    `json:"poll_interval_seconds,omitempty"`
}

// JobDef is the full job definition nested inside the envelope.
type JobDef struct {
	ID                string       `json:"_id"`
	User              string       `json:"user,omitempty"`
	Executor          ExecutorSpec `json:"executor"`
	Timeout           int          `json:"timeout,omitempty"`
	Retries           int          `json:"retries,omitempty"`
	BypassConcurrency bool         `json:"bypass_concurrency,omitempty"`
	Schedule          *Schedule    `json:"schedule,omitempty"`
	Completion        *Completion  `json:"completion,omitempty"`
	Source            *Source      `json:"source,omitempty"`
}

// JobEnvelope is the top-level payload dispatched by the scheduler.
type JobEnvelope struct {
	JobID        string            `json:"job_id"`
	RunID        string            `json:"run_id"`
	DispatchTS   float64           `json:"dispatch_ts"`
	EnqueuedTS   float64           `json:"enqueued_ts"`
	RetryAttempt int               `json:"retry_attempt"`
	Params       map[string]string `json:"params,omitempty"`
	Job          JobDef            `json:"job"`
}

// ExecResult carries the outcome of a job execution.
type ExecResult struct {
	ReturnCode int
	Stdout     string
	Stderr     string
	// SourceFetchMs and EnvPrepMs are populated by Execute/execPython when
	// applicable, mirroring the Python worker's run_end timing fields
	// (timings["source_fetch_ms"]/["env_prep_ms"] in worker/executor.py).
	// Zero when the corresponding step didn't run for this job.
	SourceFetchMs float64
	EnvPrepMs     float64
	// TimedOut is set explicitly when the job's context deadline was
	// exceeded, decoupled from ReturnCode: a command that legitimately
	// exits 124 on its own must not be misclassified as a timeout, mirroring
	// worker/worker.py's timed_out_holder.
	TimedOut bool
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

// Execute runs the job described by env. Stdout/stderr lines are streamed to
// the optional callback functions as they are produced.
func Execute(ctx context.Context, env *JobEnvelope, onStdout, onStderr func(string)) *ExecResult {
	spec := &env.Job.Executor
	execType := strings.ToLower(strings.TrimSpace(spec.Type))
	if execType == "" {
		execType = "shell"
	}

	// Sensor executor: delegate entirely to the polling loop, before any of
	// the source-fetch/impersonation/job-timeout machinery below. A sensor
	// job manages its own bounded loop via timeout_seconds, not the generic
	// job-level timeout, mirroring worker/executor.py's early dispatch
	// (execute_job returns _execute_sensor(...) before touching source
	// fetch, env prep, or the per-command timeout).
	if execType == "sensor" {
		return execSensor(ctx, spec, onStdout)
	}

	// Build merged environment: OS env + executor env + params.
	mergedEnv := buildEnv(spec.Env, env.Params)
	workdir := spec.Workdir
	args := spec.Args

	// Impersonation / Kerberos
	impersonateUser := strings.TrimSpace(spec.ImpersonateUser)
	kerberos := spec.Kerberos

	if (impersonateUser != "" || len(kerberos) > 0) && runtime.GOOS != "linux" && runtime.GOOS != "darwin" {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("impersonation/kerberos not supported on %s", runtime.GOOS)}
	}

	// Kerberos bootstrap
	if len(kerberos) > 0 && kerberos["principal"] != "" && kerberos["keytab"] != "" {
		if cc := kerberos["ccache"]; cc != "" {
			mergedEnv["KRB5CCNAME"] = cc
		}
		if err := kerberosInit(ctx, kerberos, impersonateUser, mergedEnv); err != nil {
			return &ExecResult{ReturnCode: 1, Stderr: err.Error()}
		}
	}

	// Apply job-level timeout via context.
	if env.Job.Timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, time.Duration(env.Job.Timeout)*time.Second)
		defer cancel()
	}

	// Source fetching (git/copy/rsync).
	var sourceFetchMs float64
	hadSource := false
	if src := env.Job.Source; src != nil && src.URL != "" {
		hadSource = true
		fetchStart := time.Now()
		jobID := env.JobID
		if jobID == "" {
			jobID = env.Job.ID
		}
		tmpDir, err := os.MkdirTemp(tempDir(), fmt.Sprintf("hydra-source-%s-", jobID))
		if err != nil {
			return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to create source temp dir: %v", err)}
		}
		defer os.RemoveAll(tmpDir)

		protocol := src.Protocol
		if protocol == "" {
			protocol = "git"
		}
		var fetchErr error
		switch protocol {
		case "copy":
			fetchErr = source.FetchCopy(src.URL, tmpDir)
		case "rsync":
			fetchErr = source.FetchRsync(src.URL, tmpDir, src.Token)
		default:
			sparsePath := ""
			if src.Sparse {
				sparsePath = src.Path
			}
			fetchErr = source.FetchGit(src.URL, src.Ref, tmpDir, src.Token, sparsePath)
		}
		if fetchErr != nil {
			return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to fetch source: %v", fetchErr)}
		}

		basePath := tmpDir
		if src.Path != "" {
			basePath = filepath.Join(basePath, src.Path)
		}
		if workdir != "" {
			if filepath.IsAbs(workdir) {
				workdir = filepath.Join(basePath, strings.TrimLeft(workdir, "/\\"))
			} else {
				workdir = filepath.Join(basePath, workdir)
			}
		} else {
			workdir = basePath
		}
		sourceFetchMs = float64(time.Since(fetchStart).Microseconds()) / 1000.0
	}

	var result *ExecResult
	switch execType {
	case "shell":
		result = execShell(ctx, spec, args, mergedEnv, workdir, impersonateUser, onStdout, onStderr)
	case "external":
		result = execExternal(ctx, spec, args, mergedEnv, workdir, impersonateUser, onStdout, onStderr)
	case "batch":
		result = execBatch(ctx, spec, args, mergedEnv, workdir, onStdout, onStderr)
	case "python":
		result = execPython(ctx, spec, args, mergedEnv, workdir, impersonateUser, onStdout, onStderr)
	case "powershell":
		result = execPowershell(ctx, spec, args, mergedEnv, workdir, impersonateUser, onStdout, onStderr)
	case "sql":
		result = execSQL(ctx, spec, mergedEnv, onStdout, onStderr)
	case "http":
		result = execHTTP(ctx, spec, onStdout, onStderr)
	default:
		result = &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("unsupported executor type: %s", execType)}
	}
	if hadSource {
		result.SourceFetchMs = sourceFetchMs
	}
	return result
}

// ---------------------------------------------------------------------------
// Executor type handlers
// ---------------------------------------------------------------------------

func execShell(ctx context.Context, spec *ExecutorSpec, args []string, env map[string]string, workdir, impersonateUser string, onStdout, onStderr func(string)) *ExecResult {
	script := spec.Script
	if script == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "shell executor requires a non-empty script"}
	}

	shell := spec.Shell
	if shell == "" {
		shell = "bash"
	}

	tmp, err := writeTempFile("hydra-sh-", ".sh", script)
	if err != nil {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to write temp script: %v", err)}
	}
	defer os.Remove(tmp)

	var cmd []string
	if shell == "bash" {
		bashPath := strings.TrimSpace(os.Getenv("HYDRA_SHELL_PATH"))
		if bashPath == "" {
			bashPath = "/bin/bash"
		}
		cmd = append([]string{bashPath, "-l", tmp}, args...)
	} else {
		cmd = append([]string{shell, tmp}, args...)
	}
	cmd, impErr := withImpersonation(cmd, impersonateUser)
	if impErr != nil {
		return &ExecResult{ReturnCode: 1, Stderr: impErr.Error()}
	}
	return runCommand(ctx, cmd, env, workdir, onStdout, onStderr)
}

func execExternal(ctx context.Context, spec *ExecutorSpec, args []string, env map[string]string, workdir, impersonateUser string, onStdout, onStderr func(string)) *ExecResult {
	binary := spec.Command
	if binary == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "external executor requires a non-empty command"}
	}
	cmd := append([]string{binary}, args...)
	cmd, impErr := withImpersonation(cmd, impersonateUser)
	if impErr != nil {
		return &ExecResult{ReturnCode: 1, Stderr: impErr.Error()}
	}
	return runCommand(ctx, cmd, env, workdir, onStdout, onStderr)
}

func execBatch(ctx context.Context, spec *ExecutorSpec, args []string, env map[string]string, workdir string, onStdout, onStderr func(string)) *ExecResult {
	script := spec.Script
	if script == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "batch executor requires a non-empty script"}
	}

	shell := spec.Shell
	if shell == "" {
		shell = "cmd"
	}

	suffix := ".sh"
	if shell == "cmd" {
		suffix = ".bat"
	}

	tmp, err := writeTempFile("hydra-batch-", suffix, script)
	if err != nil {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to write temp script: %v", err)}
	}
	defer os.Remove(tmp)

	var cmd []string
	if shell == "cmd" {
		cmd = append([]string{"cmd", "/c", tmp}, args...)
	} else {
		cmd = append([]string{shell, tmp}, args...)
	}
	return runCommand(ctx, cmd, env, workdir, onStdout, onStderr)
}

func execPython(ctx context.Context, spec *ExecutorSpec, args []string, env map[string]string, workdir, impersonateUser string, onStdout, onStderr func(string)) *ExecResult {
	envPrepStart := time.Now()
	code := spec.Code
	if code == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "python executor requires non-empty code"}
	}

	interpreter := spec.Interpreter
	if interpreter == "" {
		interpreter = findPython()
		if interpreter == "" {
			return &ExecResult{ReturnCode: 1, Stderr: "no python interpreter found (tried python3, python)"}
		}
	}

	tmp, err := writeTempFile("hydra-py-", ".py", code)
	if err != nil {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to write temp script: %v", err)}
	}
	defer os.Remove(tmp)

	cmd := append([]string{interpreter, tmp}, args...)
	cmd, impErr := withImpersonation(cmd, impersonateUser)
	if impErr != nil {
		return &ExecResult{ReturnCode: 1, Stderr: impErr.Error()}
	}
	// env_prep_ms covers interpreter resolution + temp-file setup, mirroring
	// worker/executor.py's timings["env_prep_ms"] (Python's venv/interpreter
	// prep step) — measured up to but not including the actual run.
	envPrepMs := float64(time.Since(envPrepStart).Microseconds()) / 1000.0
	result := runCommand(ctx, cmd, env, workdir, onStdout, onStderr)
	result.EnvPrepMs = envPrepMs
	return result
}

func execPowershell(ctx context.Context, spec *ExecutorSpec, args []string, env map[string]string, workdir, impersonateUser string, onStdout, onStderr func(string)) *ExecResult {
	script := spec.Script
	if script == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "powershell executor requires a non-empty script"}
	}

	shell := spec.Shell
	if shell == "" {
		shell = "pwsh"
	}

	cmd := append([]string{shell, "-NoProfile", "-Command", script}, args...)
	cmd, impErr := withImpersonation(cmd, impersonateUser)
	if impErr != nil {
		return &ExecResult{ReturnCode: 1, Stderr: impErr.Error()}
	}
	return runCommand(ctx, cmd, env, workdir, onStdout, onStderr)
}

// execSQL executes a SQL query by generating and running a small Python driver
// script (matching the Python worker strategy). The Go worker uses Python as
// the SQL execution bridge to avoid compiling heavy native DB drivers.
func execSQL(ctx context.Context, spec *ExecutorSpec, env map[string]string, onStdout, onStderr func(string)) *ExecResult {
	connURI := spec.ConnectionURI
	if connURI == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "sql executor requires connection_uri or credential_ref"}
	}
	query := spec.Query
	if strings.TrimSpace(query) == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "sql executor requires a non-empty query"}
	}

	dialect := spec.Dialect
	if dialect == "" {
		dialect = "postgres"
	}
	maxRows := spec.MaxRows
	if maxRows <= 0 {
		maxRows = 10000
	}
	autocommit := true
	if spec.Autocommit != nil {
		autocommit = *spec.Autocommit
	}

	var driverCode string
	if dialect == "mongodb" {
		database := spec.Database
		driverCode = fmt.Sprintf(
			"import json, sys\n"+
				"try:\n"+
				"    from pymongo import MongoClient\n"+
				"except ImportError:\n"+
				"    print('pymongo is not installed on this worker', file=sys.stderr); sys.exit(1)\n"+
				"client = MongoClient(%q)\n"+
				"db = client[%q] if %q else client.get_default_database()\n"+
				"result = db.command(%q)\n"+
				"print(json.dumps(result, default=str))\n",
			connURI, database, database, query,
		)
	} else {
		var queryBlock string
		if !autocommit {
			queryBlock = fmt.Sprintf(
				"    trans = conn.begin()\n"+
					"    try:\n"+
					"        result = conn.execute(text(%q))\n"+
					"        try:\n"+
					"            rows = [dict(r._mapping) for r in result]\n"+
					"            truncated = len(rows) > %d\n"+
					"            rows = rows[:%d]\n"+
					"            print(json.dumps({\"rows\": rows, \"row_count\": len(rows), \"truncated\": truncated}, default=str))\n"+
					"        except Exception:\n"+
					"            print(json.dumps({\"rows\": [], \"row_count\": 0, \"truncated\": False, \"message\": \"query executed (no result set)\"}, default=str))\n"+
					"        trans.commit()\n"+
					"    except Exception as e:\n"+
					"        trans.rollback()\n"+
					"        raise\n",
				query, maxRows, maxRows,
			)
		} else {
			queryBlock = fmt.Sprintf(
				"    result = conn.execute(text(%q))\n"+
					"    try:\n"+
					"        rows = [dict(r._mapping) for r in result]\n"+
					"        truncated = len(rows) > %d\n"+
					"        rows = rows[:%d]\n"+
					"        print(json.dumps({\"rows\": rows, \"row_count\": len(rows), \"truncated\": truncated}, default=str))\n"+
					"    except Exception:\n"+
					"        print(json.dumps({\"rows\": [], \"row_count\": 0, \"truncated\": False, \"message\": \"query executed (no result set)\"}, default=str))\n",
				query, maxRows, maxRows,
			)
		}
		driverCode = fmt.Sprintf(
			"import json, sys\n"+
				"try:\n"+
				"    from sqlalchemy import create_engine, text\n"+
				"except ImportError:\n"+
				"    print('sqlalchemy is not installed on this worker', file=sys.stderr); sys.exit(1)\n"+
				"engine = create_engine(%q)\n"+
				"with engine.connect() as conn:\n"+
				"%s",
			connURI, queryBlock,
		)
	}

	interpreter := findPython()
	if interpreter == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "no python interpreter found to run SQL driver script"}
	}

	tmp, err := writeTempFile("hydra-sql-", ".py", driverCode)
	if err != nil {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to write SQL driver script: %v", err)}
	}
	defer os.Remove(tmp)

	return runCommand(ctx, []string{interpreter, tmp}, env, "", onStdout, onStderr)
}

// execHTTP performs an HTTP request and returns the response.
func execHTTP(ctx context.Context, spec *ExecutorSpec, onStdout, onStderr func(string)) *ExecResult {
	targetURL := spec.URL
	if targetURL == "" {
		return &ExecResult{ReturnCode: 1, Stderr: "http executor requires a non-empty url"}
	}

	method := strings.ToUpper(spec.Method)
	if method == "" {
		method = "GET"
	}

	timeoutSec := spec.TimeoutSeconds
	if timeoutSec <= 0 {
		timeoutSec = 30
	}

	var bodyReader io.Reader
	if spec.Body != "" {
		bodyReader = strings.NewReader(spec.Body)
	}

	req, err := http.NewRequestWithContext(ctx, method, targetURL, bodyReader)
	if err != nil {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("failed to build request: %v", err)}
	}
	for k, v := range spec.Headers {
		req.Header.Set(k, v)
	}

	client := &http.Client{Timeout: time.Duration(timeoutSec) * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("http request failed: %v", err)}
	}
	defer resp.Body.Close()

	respBody, _ := io.ReadAll(resp.Body)
	respHeaders := make(map[string]string)
	for k := range resp.Header {
		respHeaders[k] = resp.Header.Get(k)
	}

	result := map[string]interface{}{
		"status":  resp.StatusCode,
		"headers": respHeaders,
		"body":    string(respBody),
	}
	resultJSON, _ := json.Marshal(result)
	resultStr := string(resultJSON)

	if onStdout != nil {
		onStdout(resultStr)
	}

	expectedStatus := spec.ExpectedStatus
	if len(expectedStatus) == 0 {
		expectedStatus = []int{200}
	}
	statusOK := false
	for _, s := range expectedStatus {
		if s == resp.StatusCode {
			statusOK = true
			break
		}
	}
	if !statusOK {
		return &ExecResult{ReturnCode: 1, Stdout: resultStr, Stderr: fmt.Sprintf("unexpected status %d", resp.StatusCode)}
	}

	return &ExecResult{ReturnCode: 0, Stdout: resultStr}
}

// ---------------------------------------------------------------------------
// Impersonation / Kerberos
// ---------------------------------------------------------------------------

// withImpersonation wraps cmd with sudo if impersonateUser is set.
func withImpersonation(cmd []string, user string) ([]string, error) {
	if user == "" {
		return cmd, nil
	}
	switch runtime.GOOS {
	case "linux", "darwin":
		return append([]string{"sudo", "-n", "-u", user, "--"}, cmd...), nil
	default:
		return nil, fmt.Errorf("impersonation not supported on %s; configure the worker service to run as the target user", runtime.GOOS)
	}
}

// kerberosInit runs kinit to bootstrap Kerberos authentication.
func kerberosInit(ctx context.Context, kerberos map[string]string, user string, env map[string]string) error {
	principal := kerberos["principal"]
	keytab := kerberos["keytab"]
	if principal == "" || keytab == "" {
		return nil
	}
	cmd := []string{"kinit", "-kt", keytab, principal}
	if user != "" {
		var err error
		cmd, err = withImpersonation(cmd, user)
		if err != nil {
			return err
		}
	}
	result := runCommand(ctx, cmd, env, "", nil, nil)
	if result.ReturnCode != 0 {
		return fmt.Errorf("kerberos init failed: %s", result.Stderr)
	}
	return nil
}

// ---------------------------------------------------------------------------
// Core subprocess runner
// ---------------------------------------------------------------------------

const (
	// exitCodeTimeout matches the Python worker's convention (the `timeout(1)`
	// coreutils exit code) rather than a raw SIGKILL exit status, so exit
	// codes agree across both worker flavors. The actual "was this a timeout"
	// decision for run_end status is carried separately via ExecResult.TimedOut
	// — a legitimately-124-returning command must not be misclassified.
	exitCodeTimeout  = 124
	exitCodeCanceled = 130 // SIGINT
)

// pipeWaitDelay is how long runCommand keeps reading a job's output once the
// process has exited or been killed. A child the job started (a `sleep`, a
// script run by bash) inherits the output pipes and can hold them open long
// after the process the worker started is gone; without this bound a timeout
// or kill was reported only when that child finished. Matches the Python
// worker, which stops reading 1 s after the process ends. A variable so tests
// can shorten it.
var pipeWaitDelay = time.Second

// lineWriter splits a process's output into lines with no length limit,
// copying each line (plus "\n") into buf and handing it to cb. It replaces a
// bufio.Scanner, whose 64 KiB line limit threw away the rest of the output
// after one long line (an SQL result printed as a single JSON line, say).
//
// Write only splits and buffers, so the pipe is read at full speed. cb runs
// on a goroutine of its own, fed through an unbounded queue, because the
// worker's callbacks make Redis calls per line: run inline they could slow
// reading enough that the pipe wait (pipeWaitDelay) ran out while the job's
// own output was still buffered, and a successful run lost its last lines.
//
// os/exec copies each stream on a goroutine of its own, so one lineWriter is
// only ever written by one goroutine, and buf is read only after Cmd.Wait
// has returned and finish has been called.
type lineWriter struct {
	buf     *strings.Builder
	cb      func(string)
	pending []byte

	mu     sync.Mutex
	queue  []string
	closed bool
	wake   chan struct{} // capacity 1: "the queue may have lines"
	done   chan struct{} // closed when the delivery goroutine has finished
}

func newLineWriter(buf *strings.Builder, cb func(string)) *lineWriter {
	lw := &lineWriter{buf: buf, cb: cb}
	if cb != nil {
		lw.wake = make(chan struct{}, 1)
		lw.done = make(chan struct{})
		go lw.deliver()
	}
	return lw
}

func (lw *lineWriter) Write(p []byte) (int, error) {
	n := len(p)
	for len(p) > 0 {
		i := bytes.IndexByte(p, '\n')
		if i < 0 {
			lw.pending = append(lw.pending, p...)
			break
		}
		var line []byte
		if len(lw.pending) > 0 {
			lw.pending = append(lw.pending, p[:i]...)
			line = lw.pending
		} else {
			line = p[:i]
		}
		lw.emit(line)
		lw.pending = lw.pending[:0]
		p = p[i+1:]
	}
	return n, nil
}

// finish emits a last line that had no trailing newline, then waits until
// cb has been called for every line. Call it once, after Cmd.Wait.
func (lw *lineWriter) finish() {
	if len(lw.pending) > 0 {
		lw.emit(lw.pending)
		lw.pending = nil
	}
	if lw.cb == nil {
		return
	}
	lw.mu.Lock()
	lw.closed = true
	lw.mu.Unlock()
	lw.signal()
	<-lw.done
}

func (lw *lineWriter) emit(line []byte) {
	// Drop a trailing carriage return, as bufio.ScanLines did, so CRLF output
	// (Windows) reads the same as LF output.
	if n := len(line); n > 0 && line[n-1] == '\r' {
		line = line[:n-1]
	}
	text := string(line)
	lw.buf.WriteString(text)
	lw.buf.WriteByte('\n')
	if lw.cb == nil {
		return
	}
	lw.mu.Lock()
	lw.queue = append(lw.queue, text)
	lw.mu.Unlock()
	lw.signal()
}

func (lw *lineWriter) signal() {
	select {
	case lw.wake <- struct{}{}:
	default:
	}
}

// deliver calls cb for each queued line, in order, until finish is called
// and the queue is empty.
func (lw *lineWriter) deliver() {
	defer close(lw.done)
	for {
		lw.mu.Lock()
		batch := lw.queue
		lw.queue = nil
		closed := lw.closed
		lw.mu.Unlock()
		for _, line := range batch {
			safeLineCallback(lw.cb, line)
		}
		if len(batch) == 0 {
			if closed {
				return
			}
			<-lw.wake
		}
	}
}

// safeLineCallback runs an output callback. It is called on a lineWriter's
// delivery goroutine, outside runJob's panic recovery, so a panicking
// callback is contained here.
func safeLineCallback(cb func(string), line string) {
	if cb == nil {
		return
	}
	defer func() {
		if r := recover(); r != nil {
			log.Printf("[executor] output callback panicked: %v\n%s", r, debug.Stack())
		}
	}()
	cb(line)
}

// runCommand executes a command with context-based timeout and kill,
// streaming stdout/stderr lines via callbacks, and returns the aggregated
// result.
func runCommand(ctx context.Context, cmdArgs []string, env map[string]string, workdir string, onStdout, onStderr func(string)) *ExecResult {
	if len(cmdArgs) == 0 {
		return &ExecResult{ReturnCode: 1, Stderr: "empty command"}
	}

	c := exec.CommandContext(ctx, cmdArgs[0], cmdArgs[1:]...)

	// Merge environment: start with current process env, overlay extras.
	c.Env = mergeOSEnv(env)

	if workdir != "" {
		c.Dir = workdir
	}

	var stdoutBuf, stderrBuf strings.Builder
	stdoutW := newLineWriter(&stdoutBuf, onStdout)
	stderrW := newLineWriter(&stderrBuf, onStderr)
	c.Stdout = stdoutW
	c.Stderr = stderrW
	// Once the process has exited, or ctx is done and the process has been
	// killed, Wait reads the pipes for at most this long and then closes
	// them, so a child still holding them can't delay the result.
	c.WaitDelay = pipeWaitDelay

	if err := c.Start(); err != nil {
		stdoutW.finish()
		stderrW.finish()
		return &ExecResult{ReturnCode: 1, Stderr: fmt.Sprintf("start: %v", err)}
	}

	err := c.Wait()
	stdoutW.finish()
	stderrW.finish()

	// Wait returns ErrWaitDelay only when the process exited with a success
	// status but a child it left behind still held the output pipes, so Wait
	// stopped reading after pipeWaitDelay. The job itself succeeded; say why
	// its output may be cut short.
	if errors.Is(err, exec.ErrWaitDelay) {
		err = nil
		stderrBuf.WriteString("[hydra] stopped reading output: a background process still held it open after the job's process exited\n")
	}

	rc := 0
	timedOut := false
	if err != nil {
		// ctx.Err() is checked first, ahead of unwrapping *exec.ExitError:
		// exec.CommandContext kills the process on deadline/cancellation via
		// signal, and a signaled process's ExitError.ExitCode() reports -1
		// — checking that first would make the timeout/cancel branches below
		// unreachable dead code (as they were before this comment existed).
		switch {
		case ctx.Err() == context.DeadlineExceeded:
			rc = exitCodeTimeout
			timedOut = true
			stderrBuf.WriteString("process killed: timeout exceeded\n")
		case ctx.Err() == context.Canceled:
			rc = exitCodeCanceled
			stderrBuf.WriteString("process killed: canceled\n")
		default:
			var exitErr *exec.ExitError
			if errors.As(err, &exitErr) {
				rc = exitErr.ExitCode()
			} else {
				rc = 1
				stderrBuf.WriteString(fmt.Sprintf("exec error: %v\n", err))
			}
		}
	}

	return &ExecResult{
		ReturnCode: rc,
		Stdout:     stdoutBuf.String(),
		Stderr:     stderrBuf.String(),
		TimedOut:   timedOut,
	}
}

// ---------------------------------------------------------------------------
// Capability / shell detection (used during worker registration)
// ---------------------------------------------------------------------------

// Test seams for DetectCapabilities' Windows-only batch preflight.
var (
	currentGOOS = runtime.GOOS
	cmdProbe    = func() bool { return probeCmd([]string{"cmd", "/c", "echo ok"}) }
)

// DetectCapabilities returns the list of executor types this worker supports.
func DetectCapabilities() []string {
	caps := []string{"shell", "external"}

	if findPython() != "" {
		caps = append(caps, "python")
		// SQL executor uses Python as a bridge — only advertise "sql" if
		// sqlalchemy actually imports (fail-closed), mirroring the Python
		// worker's own _detect_capabilities() check.
		if sqlalchemyImportable() {
			caps = append(caps, "sql")
		}
	}
	if findPowershell() != "" {
		caps = append(caps, "powershell")
	}
	// Batch needs cmd.exe to actually run, not just a Windows GOOS —
	// mirrors the Python worker's shell-probe-gated "batch" capability.
	if currentGOOS == "windows" && cmdProbe() {
		caps = append(caps, "batch")
	}
	// HTTP executor uses Go's stdlib — always available.
	caps = append(caps, "http")
	// Sensor executor is always advertised, mirroring the Python worker:
	// the HTTP sensor path always works via stdlib regardless of "sql"
	// capability, so a sensor job isn't blocked from dispatch just because
	// this worker lacks SQL — only a sensor_type="sql" job needs "sql" too
	// (enforced scheduler-side via affinity, not here).
	caps = append(caps, "sensor")
	return caps
}

// sqlalchemyImportable reports whether the bundled Python interpreter can
// actually import sqlalchemy, mirroring findPython()/findPowershell()'s
// preflight-check pattern. Advertising "sql" without this check is a
// capability lie: execSQL/checkSQLSensor both fail at runtime otherwise.
func sqlalchemyImportable() bool {
	python := findPython()
	if python == "" {
		return false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, python, "-c", "import sqlalchemy")
	return cmd.Run() == nil
}

// DetectShells returns the list of shell interpreters available on this system.
func DetectShells() []string {
	isWindows := runtime.GOOS == "windows"
	bashPath := strings.TrimSpace(os.Getenv("HYDRA_SHELL_PATH"))
	if bashPath == "" {
		bashPath = "/bin/bash"
	}
	type probe struct {
		name string
		cmd  []string
	}

	var candidates []probe
	if isWindows {
		candidates = []probe{
			{"bash", []string{"bash", "--version"}},
			{"cmd", []string{"cmd", "/c", "echo ok"}},
			{"powershell", []string{"powershell", "-Command", "echo ok"}},
			{"pwsh", []string{"pwsh", "-Command", "echo ok"}},
		}
	} else {
		candidates = []probe{
			{"bash", []string{bashPath, "--version"}},
			{"sh", []string{"/bin/sh", "--version"}},
			{"pwsh", []string{"pwsh", "-Command", "echo ok"}},
		}
	}

	var found []string
	for _, c := range candidates {
		if probeCmd(c.cmd) {
			found = append(found, c.name)
		}
	}
	return found
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// buildEnv merges executor-level env vars and job params into a single map.
// A param FOO=bar becomes the environment variable FOO=bar and overrides a
// same-named executor env entry -- the same rule as the Python worker's
// worker/utils/params.py, pinned by tests/fixtures/param_env_contract.json.
func buildEnv(executorEnv, params map[string]string) map[string]string {
	merged := make(map[string]string, len(executorEnv)+len(params))
	for k, v := range executorEnv {
		merged[k] = v
	}
	for k, v := range params {
		merged[k] = v
	}
	return merged
}

// mergeOSEnv returns os.Environ() with the extra key=value pairs overlaid.
func mergeOSEnv(extra map[string]string) []string {
	base := os.Environ()
	if len(extra) == 0 {
		return base
	}
	// Index existing vars for fast override.
	idx := make(map[string]int, len(base))
	for i, entry := range base {
		if k, _, ok := strings.Cut(entry, "="); ok {
			idx[k] = i
		}
	}
	for k, v := range extra {
		if i, exists := idx[k]; exists {
			base[i] = k + "=" + v
		} else {
			base = append(base, k+"="+v)
		}
	}
	return base
}

// tempDir returns the configured scratch directory for executor temp files.
// Returns "" (OS default) when HYDRA_TEMP_DIR is not set.
func tempDir() string {
	return strings.TrimSpace(os.Getenv("HYDRA_TEMP_DIR"))
}

// writeTempFile creates a temporary file with the given prefix, suffix, and
// content, returning its path. The caller is responsible for removal.
// Honours HYDRA_TEMP_DIR for non-containerized environments.
func writeTempFile(prefix, suffix, content string) (string, error) {
	f, err := os.CreateTemp(tempDir(), prefix+"*"+suffix)
	if err != nil {
		return "", err
	}
	path := f.Name()
	if _, err := f.WriteString(content); err != nil {
		f.Close()
		os.Remove(path)
		return "", err
	}
	if err := f.Close(); err != nil {
		os.Remove(path)
		return "", err
	}
	// Make script files executable.
	if err := os.Chmod(path, 0700); err != nil {
		log.Printf("[executor] chmod warning: %v", err)
	}
	return path, nil
}

// findPython returns the first available Python interpreter or "".
// Honours HYDRA_PYTHON_PATH for non-containerized environments.
func findPython() string {
	if configured := strings.TrimSpace(os.Getenv("HYDRA_PYTHON_PATH")); configured != "" {
		if probeCmd([]string{configured, "--version"}) {
			return configured
		}
	}
	for _, interp := range []string{"python3", "python"} {
		if probeCmd([]string{interp, "--version"}) {
			return interp
		}
	}
	return ""
}

// findPowershell returns the first available PowerShell binary or "".
func findPowershell() string {
	for _, ps := range []string{"pwsh", "powershell"} {
		if probeCmd([]string{ps, "-Command", "echo ok"}) {
			return ps
		}
	}
	return ""
}

// probeCmd runs a command with a short timeout and returns true if it exits 0.
func probeCmd(args []string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, args[0], args[1:]...)
	cmd.Stdout = nil
	cmd.Stderr = nil
	return cmd.Run() == nil
}
