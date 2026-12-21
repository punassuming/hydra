package executor

import (
	"context"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestExecShell_Basic(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-1",
		RunID: "run-1",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "echo hello world",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("expected rc=0, got %d, stderr=%s", result.ReturnCode, result.Stderr)
	}
	if !strings.Contains(result.Stdout, "hello world") {
		t.Errorf("expected stdout to contain 'hello world', got %q", result.Stdout)
	}
}

func TestExecShell_WithEnv(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-2",
		RunID: "run-2",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "echo $MY_VAR",
				Env:    map[string]string{"MY_VAR": "test_value"},
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("expected rc=0, got %d, stderr=%s", result.ReturnCode, result.Stderr)
	}
	if !strings.Contains(result.Stdout, "test_value") {
		t.Errorf("expected stdout to contain 'test_value', got %q", result.Stdout)
	}
}

func TestExecShell_Timeout(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-3",
		RunID: "run-3",
		Job: JobDef{
			Timeout: 1,
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "sleep 30",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != exitCodeTimeout {
		t.Fatalf("expected rc=%d (exitCodeTimeout), got %d", exitCodeTimeout, result.ReturnCode)
	}
	if result.ReturnCode != 124 {
		t.Fatalf("expected exitCodeTimeout to be 124 (matching the Python worker's convention), got %d", result.ReturnCode)
	}
	if !result.TimedOut {
		t.Error("expected TimedOut to be true for a job that exceeded its timeout")
	}
}

func TestExecShell_Failure(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-4",
		RunID: "run-4",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "exit 42",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 42 {
		t.Errorf("expected rc=42, got %d", result.ReturnCode)
	}
}

func TestExecExternal(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-5",
		RunID: "run-5",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:    "external",
				Command: "echo",
				Args:    []string{"hello", "external"},
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("expected rc=0, got %d, stderr=%s", result.ReturnCode, result.Stderr)
	}
	if !strings.Contains(result.Stdout, "hello external") {
		t.Errorf("expected stdout to contain 'hello external', got %q", result.Stdout)
	}
}

func TestExecute_SourceFetchMsPopulatedForSourceJob(t *testing.T) {
	srcDir := t.TempDir()
	if err := os.WriteFile(srcDir+"/hello.txt", []byte("hi"), 0644); err != nil {
		t.Fatalf("failed to seed source dir: %v", err)
	}
	env := &JobEnvelope{
		JobID: "test-source",
		RunID: "run-source",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "cat hello.txt",
			},
			Source: &Source{URL: srcDir, Protocol: "copy"},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("expected rc=0, got %d, stderr=%s", result.ReturnCode, result.Stderr)
	}
	if result.SourceFetchMs <= 0 {
		t.Errorf("expected SourceFetchMs > 0 for a job with a source, got %v", result.SourceFetchMs)
	}
}

func TestExecute_SourceFetchMsZeroWithoutSource(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-no-source",
		RunID: "run-no-source",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "echo hi",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.SourceFetchMs != 0 {
		t.Errorf("expected SourceFetchMs == 0 for a job without a source, got %v", result.SourceFetchMs)
	}
}

func TestExecShell_StreamCallbacks(t *testing.T) {
	var stdoutLines []string
	env := &JobEnvelope{
		JobID: "test-6",
		RunID: "run-6",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "echo line1\necho line2\necho line3",
			},
		},
	}
	result := Execute(context.Background(), env,
		func(line string) { stdoutLines = append(stdoutLines, line) },
		nil,
	)
	if result.ReturnCode != 0 {
		t.Fatalf("expected rc=0, got %d", result.ReturnCode)
	}
	if len(stdoutLines) != 3 {
		t.Errorf("expected 3 stdout callback calls, got %d", len(stdoutLines))
	}
}

func TestExecShell_EmptyScript(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-7",
		RunID: "run-7",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 1 {
		t.Errorf("expected rc=1 for empty script, got %d", result.ReturnCode)
	}
}

func TestExecShell_Params(t *testing.T) {
	env := &JobEnvelope{
		JobID:  "test-8",
		RunID:  "run-8",
		Params: map[string]string{"FOO": "bar"},
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:   "shell",
				Script: "echo $FOO",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("expected rc=0, got %d, stderr=%s", result.ReturnCode, result.Stderr)
	}
	if !strings.Contains(result.Stdout, "bar") {
		t.Errorf("expected stdout to contain 'bar' from param, got %q", result.Stdout)
	}
}

func TestDetectCapabilities(t *testing.T) {
	caps := DetectCapabilities()
	// Should always include shell and external.
	found := make(map[string]bool)
	for _, c := range caps {
		found[c] = true
	}
	if !found["shell"] {
		t.Error("capabilities should include 'shell'")
	}
	if !found["external"] {
		t.Error("capabilities should include 'external'")
	}
}

func TestDetectShells(t *testing.T) {
	shells := DetectShells()
	// On Linux CI, bash should be available.
	found := false
	for _, s := range shells {
		if s == "bash" {
			found = true
		}
	}
	if !found {
		t.Error("DetectShells should find bash on Linux")
	}
}

func TestBuildEnv(t *testing.T) {
	env := buildEnv(
		map[string]string{"A": "1"},
		map[string]string{"B": "2"},
	)
	if env["A"] != "1" {
		t.Errorf("expected A=1, got %q", env["A"])
	}
	if env["B"] != "2" {
		t.Errorf("expected param B=2 under its raw key, got %q", env["B"])
	}
	if _, prefixed := env["HYDRA_PARAM_B"]; prefixed {
		t.Error("params must not be injected under a HYDRA_PARAM_ prefix")
	}
}

func TestUnsupportedExecutorType(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-unsupported",
		RunID: "run-unsupported",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type: "unknown_type",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 1 {
		t.Errorf("expected rc=1 for unsupported type, got %d", result.ReturnCode)
	}
	if !strings.Contains(result.Stderr, "unsupported") {
		t.Errorf("expected stderr to mention unsupported, got %q", result.Stderr)
	}
}

// Python and SQL jobs run only on Python workers: an envelope that reaches
// the Go worker anyway fails with a message that says so, and never runs.
func TestExecute_RefusesPythonOnlyJobs(t *testing.T) {
	cases := []struct {
		name string
		spec ExecutorSpec
		want string
	}{
		{"python", ExecutorSpec{Type: "python", Script: "print('hi')"}, "python jobs run only on Python workers"},
		{"python mixed case", ExecutorSpec{Type: " Python "}, "python jobs run only on Python workers"},
		{"sql", ExecutorSpec{Type: "sql"}, "sql jobs run only on Python workers"},
		{"sql sensor", ExecutorSpec{Type: "sensor", SensorType: "SQL", Target: "SELECT 1"}, "SQL sensors run only on Python workers"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var streamed []string
			env := &JobEnvelope{JobID: "job-" + tc.name, RunID: "run-" + tc.name, Job: JobDef{Executor: tc.spec}}
			result := Execute(context.Background(), env, func(l string) { streamed = append(streamed, l) }, nil)
			if result.ReturnCode != 1 {
				t.Errorf("expected rc=1, got %d", result.ReturnCode)
			}
			if !strings.Contains(result.Stderr, tc.want) {
				t.Errorf("expected stderr to contain %q, got %q", tc.want, result.Stderr)
			}
			if len(streamed) != 0 || result.Stdout != "" {
				t.Errorf("a refused job must not run; got stdout %q, streamed %v", result.Stdout, streamed)
			}
		})
	}
}

func TestExecute_HTTPSensorStillRuns(t *testing.T) {
	if msg := refusePythonOnly(&ExecutorSpec{Type: "sensor", SensorType: "http"}, "sensor"); msg != "" {
		t.Errorf("an HTTP sensor must not be refused, got %q", msg)
	}
	if msg := refusePythonOnly(&ExecutorSpec{Type: "sensor"}, "sensor"); msg != "" {
		t.Errorf("a sensor with no sensor_type (HTTP by default) must not be refused, got %q", msg)
	}
}

func TestExecHTTP_RequiresURL(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-http-1",
		RunID: "run-http-1",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type: "http",
				URL:  "",
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 1 {
		t.Errorf("expected rc=1 for empty URL, got %d", result.ReturnCode)
	}
	if !strings.Contains(result.Stderr, "url") {
		t.Errorf("expected stderr to mention url, got %q", result.Stderr)
	}
}

func TestExecHTTP_ConnectionRefused(t *testing.T) {
	env := &JobEnvelope{
		JobID: "test-http-2",
		RunID: "run-http-2",
		Job: JobDef{
			Executor: ExecutorSpec{
				Type:           "http",
				URL:            "http://127.0.0.1:1",
				TimeoutSeconds: 2,
			},
		},
	}
	result := Execute(context.Background(), env, nil, nil)
	if result.ReturnCode != 1 {
		t.Errorf("expected rc=1 for connection refused, got %d", result.ReturnCode)
	}
}

func TestWithImpersonation_Empty(t *testing.T) {
	cmd := []string{"echo", "hello"}
	result, err := withImpersonation(cmd, "")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(result) != 2 || result[0] != "echo" {
		t.Errorf("expected unchanged cmd, got %v", result)
	}
}

func TestWithImpersonation_Linux(t *testing.T) {
	if testing.Short() {
		t.Skip("skipping in short mode")
	}
	cmd := []string{"echo", "hello"}
	result, err := withImpersonation(cmd, "testuser")
	if err != nil {
		// On non-Linux/macOS this will error — that's fine
		if strings.Contains(err.Error(), "not supported") {
			t.Skip("impersonation not supported on this OS")
		}
		t.Fatalf("unexpected error: %v", err)
	}
	if result[0] != "sudo" || result[1] != "-n" || result[2] != "-u" || result[3] != "testuser" {
		t.Errorf("expected sudo prefix, got %v", result)
	}
}

func TestDetectCapabilities_IncludesHTTP(t *testing.T) {
	caps := DetectCapabilities()
	found := make(map[string]bool)
	for _, c := range caps {
		found[c] = true
	}
	if !found["http"] {
		t.Error("capabilities should include 'http'")
	}
}

func hasCap(caps []string, want string) bool {
	for _, c := range caps {
		if c == want {
			return true
		}
	}
	return false
}

func TestDetectCapabilities_BatchRequiresWindowsAndCmd(t *testing.T) {
	origOS, origProbe := currentGOOS, cmdProbe
	defer func() { currentGOOS, cmdProbe = origOS, origProbe }()

	cases := []struct {
		name   string
		goos   string
		cmdOK  bool
		expect bool
	}{
		{"windows with cmd", "windows", true, true},
		{"windows without cmd", "windows", false, false},
		{"linux even if probe would pass", "linux", true, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			currentGOOS = tc.goos
			cmdProbe = func() bool { return tc.cmdOK }
			if got := hasCap(DetectCapabilities(), "batch"); got != tc.expect {
				t.Errorf("batch advertised=%v, want %v", got, tc.expect)
			}
		})
	}
}

// The Go worker never advertises "python" or "sql", even on a host where a
// Python interpreter with SQLAlchemy is available, so the scheduler never
// sends it those jobs.
func TestDetectCapabilities_NeverPythonOrSQL(t *testing.T) {
	t.Setenv("HYDRA_PYTHON_PATH", writeFakePythonScript(t, true))
	caps := DetectCapabilities()
	for _, unwanted := range []string{"python", "sql"} {
		if hasCap(caps, unwanted) {
			t.Errorf("Go worker must not advertise %q, got %v", unwanted, caps)
		}
	}
	for _, wanted := range []string{"shell", "external", "http", "sensor"} {
		if !hasCap(caps, wanted) {
			t.Errorf("Go worker should advertise %q, got %v", wanted, caps)
		}
	}
}

// writeFakePythonScript writes a shell script standing in for a python3
// interpreter: it exits 0 for any "--version" probe, and for an "-c ..."
// probe it exits 0 if importSucceeds is true, 1 otherwise (so it looks like a
// Python with SQLAlchemy installed, or without it).
//
// On Windows a shebang script can't be started directly, so the stand-in is a
// .bat file with the same behaviour (Windows starts .bat files through cmd).
func writeFakePythonScript(t *testing.T, importSucceeds bool) string {
	t.Helper()
	dir := t.TempDir()
	exitCode := "1"
	if importSucceeds {
		exitCode = "0"
	}
	if runtime.GOOS == "windows" {
		path := filepath.Join(dir, "fake-python3.bat")
		script := "@echo off\r\n" +
			"if \"%~1\"==\"--version\" exit /b 0\r\n" +
			"if \"%~1\"==\"-c\" exit /b " + exitCode + "\r\n" +
			"exit /b 0\r\n"
		if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
			t.Fatalf("failed to write fake python script: %v", err)
		}
		return path
	}
	path := dir + "/fake-python3"
	script := "#!/bin/sh\n" +
		"case \"$1\" in\n" +
		"  --version) exit 0;;\n" +
		"  -c) exit " + exitCode + ";;\n" +
		"esac\n" +
		"exit 0\n"
	if err := os.WriteFile(path, []byte(script), 0o755); err != nil {
		t.Fatalf("failed to write fake python script: %v", err)
	}
	return path
}

func TestNonTrustedExecutionModeCannotReachHost(t *testing.T) {
	for _, mode := range []string{"sandboxed", "unknown"} {
		env := &JobEnvelope{Job: JobDef{
			ExecutionMode: mode,
			Executor:      ExecutorSpec{Type: "shell", Script: "echo must-not-run"},
		}}
		result := Execute(context.Background(), env, nil, nil)
		if result.ReturnCode != 126 || result.Stdout != "" {
			t.Fatalf("mode %q was not rejected: %+v", mode, result)
		}
	}
}
