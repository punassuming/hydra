package executor

import (
	"context"
	"strings"
	"testing"
	"time"
)

// These tests cover how runCommand reads a job's output and when it stops.
// The shell ones started as probes comparing the Go worker with the Python
// worker: before the fix a 100 KB line lost all output, and a timeout or kill
// waited until the job's child process (`sleep 20`) finished.

func TestLineWriter_SplitsAcrossWrites(t *testing.T) {
	buf := newHeadTailBuffer(1 << 26)
	var seen []string
	lw := newLineWriter(buf, func(line string) { seen = append(seen, line) })
	for _, chunk := range []string{"he", "llo\nwor", "ld\n\nlast"} {
		if n, err := lw.Write([]byte(chunk)); err != nil || n != len(chunk) {
			t.Fatalf("Write(%q) = %d, %v", chunk, n, err)
		}
	}
	lw.finish()
	want := []string{"hello", "world", "", "last"}
	if strings.Join(seen, "|") != strings.Join(want, "|") {
		t.Errorf("lines = %q, want %q", seen, want)
	}
	if got := buf.String(); got != "hello\nworld\n\nlast\n" {
		t.Errorf("buffer = %q", got)
	}
}

func TestLineWriter_DropsCarriageReturn(t *testing.T) {
	buf := newHeadTailBuffer(1 << 26)
	var seen []string
	lw := newLineWriter(buf, func(line string) { seen = append(seen, line) })
	_, _ = lw.Write([]byte("one\r\ntwo\r\n"))
	lw.finish()
	if strings.Join(seen, "|") != "one|two" || buf.String() != "one\ntwo\n" {
		t.Errorf("lines = %q, buffer = %q", seen, buf.String())
	}
}

func TestLineWriter_NoLineLengthLimit(t *testing.T) {
	long := strings.Repeat("x", 5*1024*1024)
	buf := newHeadTailBuffer(1 << 26)
	var seen []string
	lw := newLineWriter(buf, func(line string) { seen = append(seen, line) })
	// Write in pieces, as a pipe would deliver it.
	data := "ok\n" + long + "\nafter\n"
	for len(data) > 0 {
		n := 32 * 1024
		if n > len(data) {
			n = len(data)
		}
		_, _ = lw.Write([]byte(data[:n]))
		data = data[n:]
	}
	lw.finish()
	if len(seen) != 3 || seen[0] != "ok" || len(seen[1]) != len(long) || seen[2] != "after" {
		t.Fatalf("got %d lines (middle %d bytes), want ok, a %d byte line, after", len(seen), len(seen[1]), len(long))
	}
	if got := len(buf.String()); got != len("ok\n")+len(long)+len("\nafter\n") {
		t.Errorf("buffer holds %d bytes", got)
	}
}

func TestLineWriter_ContainsCallbackPanic(t *testing.T) {
	buf := newHeadTailBuffer(1 << 26)
	var seen []string
	lw := newLineWriter(buf, func(line string) {
		seen = append(seen, line)
		if line == "a" {
			panic("callback blew up")
		}
	})
	_, _ = lw.Write([]byte("a\nb\nc\n"))
	lw.finish()
	if got := buf.String(); got != "a\nb\nc\n" {
		t.Errorf("buffer = %q, want all lines captured despite the panic", got)
	}
	if len(seen) != 3 {
		t.Errorf("expected callback for every line, got %v", seen)
	}
}

func shellEnvelope(id, script string, timeout int) *JobEnvelope {
	return &JobEnvelope{
		JobID: id,
		RunID: "run-" + id,
		Job: JobDef{
			Timeout:  timeout,
			Executor: ExecutorSpec{Type: "shell", Script: script},
		},
	}
}

func TestExecShell_LongLineKeepsAllOutput(t *testing.T) {
	// A 100 KB line, then another line. bufio.Scanner's 64 KiB limit used to
	// throw away everything from the long line on, and the run still passed.
	script := "head -c 102400 /dev/zero | tr '\\0' x\necho\necho after\n"
	var lines []string
	result := Execute(context.Background(), shellEnvelope("long-line", script, 0),
		func(line string) { lines = append(lines, line) }, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("rc = %d, stderr = %s", result.ReturnCode, result.Stderr)
	}
	if !strings.Contains(result.Stdout, strings.Repeat("x", 102400)+"\n") {
		t.Errorf("stdout is missing the 100 KB line (%d bytes captured)", len(result.Stdout))
	}
	if !strings.Contains(result.Stdout, "after\n") {
		t.Errorf("stdout is missing the line after the long one")
	}
	if len(lines) != 2 || len(lines[0]) != 102400 || lines[1] != "after" {
		t.Errorf("streamed %d lines, want the long line and 'after'", len(lines))
	}
}

// slowChild is a job whose shell starts a child that outlives a 1 s timeout
// or kill; the trailing echo stops bash from replacing itself with sleep.
const slowChild = "sleep 20\necho done\n"

// stopBound is far below the child's 20 s but leaves room for slow CI hosts.
const stopBound = 10 * time.Second

func TestExecShell_TimeoutDoesNotWaitForChildProcess(t *testing.T) {
	start := time.Now()
	result := Execute(context.Background(), shellEnvelope("timeout-child", slowChild, 1), nil, nil)
	elapsed := time.Since(start)
	if !result.TimedOut || result.ReturnCode != exitCodeTimeout {
		t.Fatalf("expected a timeout (rc %d), got rc %d, timedOut %v, stderr %s",
			exitCodeTimeout, result.ReturnCode, result.TimedOut, result.Stderr)
	}
	if elapsed > stopBound {
		t.Errorf("timeout reported after %s; it waited for the child process", elapsed)
	}
}

func TestExecShell_KillDoesNotWaitForChildProcess(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	timer := time.AfterFunc(time.Second, cancel)
	defer timer.Stop()
	start := time.Now()
	result := Execute(ctx, shellEnvelope("kill-child", slowChild, 0), nil, nil)
	elapsed := time.Since(start)
	if result.ReturnCode != exitCodeCanceled || result.TimedOut {
		t.Fatalf("expected a kill (rc %d), got rc %d, timedOut %v, stderr %s",
			exitCodeCanceled, result.ReturnCode, result.TimedOut, result.Stderr)
	}
	if elapsed > stopBound {
		t.Errorf("kill reported after %s; it waited for the child process", elapsed)
	}
}

func TestExecShell_BackgroundChildDoesNotHoldTheResult(t *testing.T) {
	// The job succeeds at once but leaves a background process holding its
	// output pipes. The run must end with the job, not with the background
	// process.
	start := time.Now()
	result := Execute(context.Background(), shellEnvelope("bg-child", "sleep 20 &\necho hi\n", 0), nil, nil)
	elapsed := time.Since(start)
	if result.ReturnCode != 0 {
		t.Fatalf("rc = %d, stderr = %s", result.ReturnCode, result.Stderr)
	}
	if !strings.Contains(result.Stdout, "hi\n") {
		t.Errorf("stdout = %q, want hi", result.Stdout)
	}
	if elapsed > stopBound {
		t.Errorf("run ended after %s; it waited for the background process", elapsed)
	}
}

func TestRunCommand_SlowCallbackKeepsAllOutput(t *testing.T) {
	// The worker's line callbacks make Redis calls, so they can be slow. A
	// slow callback must not hold up reading the pipe: otherwise the 1 s
	// pipe wait runs out while the job's own output is still buffered, and
	// a successful run loses its last lines.
	script := "head -c 60000 /dev/zero | tr '\\0' x | fold -w 100\n"
	var lines int
	first := true
	result := Execute(context.Background(), shellEnvelope("slow-callback", script, 0), func(string) {
		if first {
			first = false
			time.Sleep(2 * time.Second)
		}
		lines++
	}, nil)
	if result.ReturnCode != 0 {
		t.Fatalf("rc = %d, stderr = %s", result.ReturnCode, result.Stderr)
	}
	if got := strings.Count(result.Stdout, "x"); got != 60000 {
		t.Errorf("stdout holds %d of 60000 bytes", got)
	}
	if lines != 600 {
		t.Errorf("callback saw %d of 600 lines", lines)
	}
	if strings.Contains(result.Stderr, "stopped reading output") {
		t.Errorf("stderr blames a background process that doesn't exist: %q", result.Stderr)
	}
}

func TestHeadTailBuffer_KeepsBothEndsOfALongStream(t *testing.T) {
	b := newHeadTailBuffer(10)
	for _, piece := range []string{"abc", "defgh", "ijklmnop", "qr"} {
		b.WriteString(piece)
	}
	got := b.String()
	if !strings.HasPrefix(got, "abcde") || !strings.HasSuffix(got, "nopqr") || !strings.Contains(got, "8 bytes omitted") {
		t.Fatalf("unexpected buffer text %q", got)
	}
	small := newHeadTailBuffer(100)
	small.WriteString("hello")
	if small.String() != "hello" {
		t.Fatalf("short output changed: %q", small.String())
	}
	// A long stream stays bounded in memory.
	big := newHeadTailBuffer(64)
	for i := 0; i < 10000; i++ {
		big.WriteString("0123456789")
	}
	if len(big.tail) > 2*big.half || len(big.String()) > 200 {
		t.Fatalf("buffer grew: tail %d bytes, text %d bytes", len(big.tail), len(big.String()))
	}
}
