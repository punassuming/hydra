package workspace

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestCacheGetOrCreate_Basic(t *testing.T) {
	tmpDir := t.TempDir()
	cache := &Cache{
		Root:    tmpDir,
		MaxMB:   100,
		TTL:     time.Hour,
		Persist: true,
	}

	fetchCount := 0
	src := &SourceConfig{
		URL:      "https://example.com/repo.git",
		Ref:      "main",
		Protocol: "git",
		Cache:    "auto",
	}

	path1, release1, err := cache.GetOrCreate("prod", "job1", src, func(dest string) error {
		fetchCount++
		os.WriteFile(filepath.Join(dest, "file.txt"), []byte("hello"), 0644)
		return nil
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if _, err := os.Stat(filepath.Join(path1, "file.txt")); err != nil {
		t.Error("expected file.txt in cache path")
	}
	if fetchCount != 1 {
		t.Errorf("expected 1 fetch, got %d", fetchCount)
	}
	release1()

	// Second call should reuse cache
	path2, release2, err := cache.GetOrCreate("prod", "job1", src, func(dest string) error {
		fetchCount++
		return nil
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if path1 == path2 {
		t.Error("expected each run to get its own copy of the cached entry")
	}
	if _, err := os.Stat(filepath.Join(path2, "file.txt")); err != nil {
		t.Error("expected file.txt in the run's copy")
	}
	if fetchCount != 1 {
		t.Errorf("expected 1 fetch (no re-fetch), got %d", fetchCount)
	}
	release2()
	if _, err := os.Stat(path2); !os.IsNotExist(err) {
		t.Error("expected the run's copy to be removed on release")
	}
}

func TestCacheGetOrCreate_RunsDoNotShareFiles(t *testing.T) {
	t.Setenv("WORKER_WORKSPACE_ISOLATION", "")
	cache := &Cache{Root: t.TempDir(), MaxMB: 100, TTL: time.Hour, Persist: true}
	src := &SourceConfig{URL: "file:///nowhere", Protocol: "copy", Cache: "auto"}
	fetch := func(dest string) error { return os.WriteFile(filepath.Join(dest, "f.txt"), []byte("clean"), 0o644) }
	a, releaseA, err := cache.GetOrCreate("prod", "job1", src, fetch)
	if err != nil {
		t.Fatal(err)
	}
	b, releaseB, err := cache.GetOrCreate("prod", "job1", src, fetch)
	if err != nil {
		t.Fatal(err)
	}
	defer releaseB()
	os.WriteFile(filepath.Join(a, "f.txt"), []byte("changed"), 0o644)
	releaseA()
	got, _ := os.ReadFile(filepath.Join(b, "f.txt"))
	if string(got) != "clean" {
		t.Fatalf("run b saw run a's change: %q", got)
	}
	c, releaseC, err := cache.GetOrCreate("prod", "job1", src, fetch)
	if err != nil {
		t.Fatal(err)
	}
	defer releaseC()
	got, _ = os.ReadFile(filepath.Join(c, "f.txt"))
	if string(got) != "clean" {
		t.Fatalf("the next run saw an earlier run's change: %q", got)
	}
	if _, err := os.Stat(filepath.Join(c, ".hydra_cache_ts")); !os.IsNotExist(err) {
		t.Error("the cache's own marker file was copied into the run")
	}
}

func TestCacheGetOrCreate_SharedModeKeepsTheEntry(t *testing.T) {
	t.Setenv("WORKER_WORKSPACE_ISOLATION", "shared")
	cache := &Cache{Root: t.TempDir(), MaxMB: 100, TTL: time.Hour, Persist: true}
	src := &SourceConfig{URL: "file:///nowhere", Protocol: "copy", Cache: "auto"}
	a, _, _ := cache.GetOrCreate("prod", "job1", src, func(string) error { return nil })
	b, _, _ := cache.GetOrCreate("prod", "job1", src, func(string) error { return nil })
	if a != b {
		t.Fatalf("shared mode should reuse the entry: %s vs %s", a, b)
	}
}

func TestCacheGetOrCreate_NeverMode(t *testing.T) {
	tmpDir := t.TempDir()
	cache := &Cache{
		Root:    tmpDir,
		MaxMB:   100,
		TTL:     time.Hour,
		Persist: true,
	}

	src := &SourceConfig{
		URL:      "https://example.com/repo.git",
		Ref:      "main",
		Protocol: "git",
		Cache:    "never",
	}

	path1, release1, err := cache.GetOrCreate("prod", "job1", src, func(dest string) error {
		os.WriteFile(filepath.Join(dest, "file.txt"), []byte("hello"), 0644)
		return nil
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	path2, release2, err := cache.GetOrCreate("prod", "job1", src, func(dest string) error {
		os.WriteFile(filepath.Join(dest, "file.txt"), []byte("hello"), 0644)
		return nil
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if path1 == path2 {
		t.Error("never mode should create different paths")
	}

	release1()
	release2()

	// After release, temp dirs should be cleaned
	if _, err := os.Stat(path1); err == nil {
		t.Error("expected path1 to be cleaned up")
	}
	if _, err := os.Stat(path2); err == nil {
		t.Error("expected path2 to be cleaned up")
	}
}

func TestCacheGetOrCreate_AlwaysModeMiss(t *testing.T) {
	tmpDir := t.TempDir()
	cache := &Cache{
		Root:    tmpDir,
		MaxMB:   100,
		TTL:     time.Hour,
		Persist: true,
	}

	src := &SourceConfig{
		URL:      "https://example.com/repo.git",
		Ref:      "main",
		Protocol: "git",
		Cache:    "always",
	}

	_, _, err := cache.GetOrCreate("prod", "job1", src, func(dest string) error {
		return nil
	})
	if err == nil {
		t.Error("expected error for always mode with cache miss")
	}
}

func TestCacheKey_Deterministic(t *testing.T) {
	src := &SourceConfig{
		URL:      "https://example.com/repo.git",
		Ref:      "main",
		Path:     "subdir",
		Protocol: "git",
	}
	key1 := cacheKey(src)
	key2 := cacheKey(src)
	if key1 != key2 {
		t.Errorf("expected deterministic cache key, got %q and %q", key1, key2)
	}

	src2 := &SourceConfig{
		URL:      "https://example.com/other.git",
		Ref:      "main",
		Path:     "subdir",
		Protocol: "git",
	}
	key3 := cacheKey(src2)
	if key1 == key3 {
		t.Error("expected different cache keys for different URLs")
	}
}

func TestDirSizeMB(t *testing.T) {
	tmpDir := t.TempDir()
	// Create a 1KB file
	data := make([]byte, 1024)
	os.WriteFile(filepath.Join(tmpDir, "test.bin"), data, 0644)
	size := dirSizeMB(tmpDir)
	if size < 0.0009 || size > 0.002 {
		t.Errorf("expected ~0.001 MB, got %f", size)
	}
}

func TestCleanupAll_Persist(t *testing.T) {
	tmpDir := t.TempDir()
	cache := &Cache{
		Root:    tmpDir,
		MaxMB:   100,
		TTL:     time.Hour,
		Persist: true,
	}
	cache.CleanupAll()
	// Root should still exist
	if _, err := os.Stat(tmpDir); err != nil {
		t.Error("expected root to persist")
	}
}

func TestCleanupAll_NoPersist(t *testing.T) {
	tmpDir := t.TempDir()
	subDir := filepath.Join(tmpDir, "cache")
	os.MkdirAll(subDir, 0755)
	cache := &Cache{
		Root:    subDir,
		MaxMB:   100,
		TTL:     time.Hour,
		Persist: false,
	}
	cache.CleanupAll()
	// Root should be removed
	if _, err := os.Stat(subDir); err == nil {
		t.Error("expected root to be removed when persist=false")
	}
}
