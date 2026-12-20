package knowledge

import (
	"context"
	"errors"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

type fakeEmbedder struct {
	dim   int
	vecs  map[string][]float32
	calls [][]string
	model string
}

func (f *fakeEmbedder) Embed(ctx context.Context, model string, inputs []string) ([][]float32, error) {
	f.model = model
	f.calls = append(f.calls, append([]string(nil), inputs...))
	out := make([][]float32, len(inputs))
	keys := make([]string, 0, len(f.vecs))
	for key := range f.vecs {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for i, in := range inputs {
		vec := make([]float32, f.dim)
		lower := strings.ToLower(in)
		matched := false
		for _, key := range keys {
			if strings.Contains(lower, key) {
				copy(vec, f.vecs[key])
				matched = true
				break
			}
		}
		if !matched {
			vec[f.dim-1] = 1
		}
		out[i] = vec
	}
	return out, nil
}

func testMeta() Meta {
	return Meta{
		EmbeddingModel: "test-embed:1",
		Dimensions:     3,
		GenerationID:   "test-gen",
		Templates: EmbedTemplates{
			QueryTemplate:    "task: search result | query: {text}",
			DocumentTemplate: "title: {title} | text: {text}",
		},
	}
}

func TestIngestSearchAndTypeFilter(t *testing.T) {
	dir := t.TempDir()
	dataDir := filepath.Join(dir, "data")
	files := map[string]string{
		"ingredients/hop-cascade.md": "# Cascade Hops\n\nCascade is citrusy and floral.",
		"ingredients/hop-citra.md":   "# Citra Hops\n\nCitra is tropical and fruity.",
		"tables/subs.csv":            "name,substitute,type\nCascade,Citra,hop\n",
	}
	for rel, content := range files {
		p := filepath.Join(dataDir, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	dbPath := filepath.Join(dir, "knowledge.db")
	store, err := Open(dbPath, testMeta())
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	status, err := store.Status()
	if err != nil || status.Ready || status.Reason != "not_ingested" {
		t.Fatalf("empty status: %+v err=%v", status, err)
	}
	if _, err := store.Search([]float32{1, 0, 0}, 3, nil); !errors.Is(err, ErrNoKnowledge) {
		t.Fatalf("expected ErrNoKnowledge, got %v", err)
	}

	emb := &fakeEmbedder{dim: 3, vecs: map[string][]float32{
		"cascade": {1, 0, 0},
		"citra":   {0, 1, 0},
	}}
	meta := testMeta()
	stats, err := Ingest(context.Background(), store, emb, meta, []string{dataDir}, 2, nil)
	if err != nil {
		t.Fatal(err)
	}
	if stats.Documents != 3 || stats.Chunks != 3 {
		t.Fatalf("stats = %+v", stats)
	}
	if stats.ChunksByType["hop"] != 3 {
		t.Fatalf("type counts = %v", stats.ChunksByType)
	}
	if emb.model != meta.EmbeddingModel {
		t.Fatalf("embed model = %q", emb.model)
	}
	// Every document input must carry the EmbeddingGemma document prefix and
	// title; batches cap at batchSize=2 -> 2 calls.
	if len(emb.calls) != 2 || len(emb.calls[0]) != 2 || len(emb.calls[1]) != 1 {
		t.Fatalf("unexpected batch calls: %v", emb.calls)
	}
	for _, call := range emb.calls {
		for _, in := range call {
			if !strings.HasPrefix(in, "title: ") || !strings.Contains(in, " | text: ") {
				t.Fatalf("document prefix missing: %q", in)
			}
		}
	}
	if got := DocumentInputWithTemplate("title: {title} | text: {text}", "", "body"); got != "title: none | text: body" {
		t.Fatalf("untitled document input = %q", got)
	}
	if got := QueryInputWithTemplate("task: search result | query: {text}", "hops?"); got != "task: search result | query: hops?" {
		t.Fatalf("query input = %q", got)
	}
	if got := DocumentInput("", "body"); got != "body" {
		t.Fatalf("default document template = %q", got)
	}
	if got := QueryInput("hops?"); got != "Instruct: Given a brewing question, retrieve relevant brewing documents that answer the question\nQuery: hops?" {
		t.Fatalf("default query template = %q", got)
	}

	status, err = store.Status()
	if err != nil || !status.Ready || status.BuildID == 0 || status.ChunkCount != 3 {
		t.Fatalf("ready status: %+v err=%v", status, err)
	}
	if status.TypeCounts["hop"] != 3 {
		t.Fatalf("status counts: %v", status.TypeCounts)
	}

	hits, err := store.Search([]float32{1, 0, 0}, 2, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(hits) != 2 {
		t.Fatalf("hits = %d", len(hits))
	}
	// Both the Cascade hop doc and the Cascade table row embed to [1,0,0];
	// ties break on store order, so the hop doc comes first.
	if hits[0].Chunk.Title != "Cascade Hops" || math.Abs(hits[0].Score-1) > 1e-6 {
		t.Fatalf("top hit = %+v", hits[0])
	}
	if hits[1].Chunk.Source != "tables/subs.csv" || math.Abs(hits[1].Score-1) > 1e-6 {
		t.Fatalf("second hit = %+v", hits[1])
	}
	citraHits, err := store.Search([]float32{0, 1, 0}, 1, nil)
	if err != nil || len(citraHits) != 1 || citraHits[0].Chunk.Title != "Citra Hops" {
		t.Fatalf("citra search = %+v err=%v", citraHits, err)
	}
	// CSV `type` column marks the row as hop, so a table filter is empty and
	// a hop filter includes all three chunks.
	filtered, err := store.Search([]float32{1, 0, 0}, 5, []string{"table"})
	if err != nil || len(filtered) != 0 {
		t.Fatalf("table filter = %+v err=%v", filtered, err)
	}
	filtered, err = store.Search([]float32{1, 0, 0}, 5, []string{"hop"})
	if err != nil || len(filtered) != 3 {
		t.Fatalf("hop filter = %+v err=%v", filtered, err)
	}
	if _, err := store.Search([]float32{1, 0}, 1, nil); err == nil {
		t.Fatal("wrong query dimension should fail")
	}
}

func TestReplaceBuildCacheAndAtomicity(t *testing.T) {
	store, err := Open(filepath.Join(t.TempDir(), "k.db"), testMeta())
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	meta := testMeta()
	chunks := []Chunk{
		{Source: "a.md", Type: "hop", Title: "A", Content: "a"},
		{Source: "b.md", Type: "malt", Title: "B", Content: "b"},
	}
	vectors := [][]float32{{1, 0, 0}, {0, 1, 0}}
	first, err := store.ReplaceBuild(context.Background(), meta, chunks, vectors)
	if err != nil {
		t.Fatal(err)
	}
	hits, err := store.Search([]float32{1, 0, 0}, 1, nil)
	if err != nil || hits[0].Chunk.Title != "A" {
		t.Fatalf("first search: %+v err=%v", hits, err)
	}
	// Invalid dimension must leave the existing build untouched.
	bad := make([][]float32, len(chunks))
	for i := range vectors {
		bad[i] = append([]float32(nil), vectors[i]...)
	}
	bad[1] = []float32{0, 1}
	if _, err := store.ReplaceBuild(context.Background(), meta, chunks, bad); err == nil {
		t.Fatal("expected dimension validation error")
	}
	hits, err = store.Search([]float32{1, 0, 0}, 2, nil)
	if err != nil || len(hits) != 2 {
		t.Fatalf("build changed after failed replace: %+v err=%v", hits, err)
	}
	// New build replaces old atomically and invalidates cache.
	chunks2 := []Chunk{{Source: "c.md", Type: "yeast", Title: "C", Content: "c"}}
	second, err := store.ReplaceBuild(context.Background(), meta, chunks2, [][]float32{{0, 0, 1}})
	if err != nil {
		t.Fatal(err)
	}
	if second.BuildID <= first.BuildID {
		t.Fatalf("build ids: first=%d second=%d", first.BuildID, second.BuildID)
	}
	hits, err = store.Search([]float32{0, 0, 1}, 5, nil)
	if err != nil || len(hits) != 1 || hits[0].Chunk.Title != "C" {
		t.Fatalf("search after replace: %+v err=%v", hits, err)
	}
	status, _ := store.Status()
	if status.ChunkCount != 1 || status.TypeCounts["yeast"] != 1 || status.TypeCounts["hop"] != 0 {
		t.Fatalf("status after replace: %+v", status)
	}
	var builds int
	if err := store.db.QueryRow(`SELECT COUNT(*) FROM builds`).Scan(&builds); err != nil || builds != 1 {
		t.Fatalf("old build not deleted: %d err=%v", builds, err)
	}
}

func TestMetadataCompatibilityRefusesMismatch(t *testing.T) {
	path := filepath.Join(t.TempDir(), "k.db")
	store, err := Open(path, testMeta())
	if err != nil {
		t.Fatal(err)
	}
	meta := testMeta()
	if _, err := store.ReplaceBuild(context.Background(), meta,
		[]Chunk{{Source: "a.md", Type: "hop", Title: "A", Content: "a"}},
		[][]float32{{1, 0, 0}}); err != nil {
		t.Fatal(err)
	}
	store.Close()

	// Reopen with a different embedding model: query must be refused.
	wrong := Meta{EmbeddingModel: "other-model", Dimensions: 3, GenerationID: "test-gen"}
	store2, err := Open(path, wrong)
	if err != nil {
		t.Fatal(err)
	}
	defer store2.Close()
	_, err = store2.Search([]float32{1, 0, 0}, 1, nil)
	var mismatch *MetadataMismatchError
	if !errors.As(err, &mismatch) {
		t.Fatalf("expected MetadataMismatchError, got %v", err)
	}
	if mismatch.Stored.EmbeddingModel != "test-embed:1" || mismatch.Expected.EmbeddingModel != "other-model" {
		t.Fatalf("mismatch details: %+v", mismatch)
	}
	status, err := store2.Status()
	if err != nil || status.Ready || !strings.Contains(status.Reason, "metadata mismatch") {
		t.Fatalf("mismatched status: %+v err=%v", status, err)
	}
}

func TestIngestRejectsDimensionMismatchAndEmptyDirs(t *testing.T) {
	dir := t.TempDir()
	dataDir := filepath.Join(dir, "data")
	if err := os.MkdirAll(dataDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dataDir, "hop-x.md"), []byte("# X\n\nbody"), 0o644); err != nil {
		t.Fatal(err)
	}
	store, err := Open(filepath.Join(dir, "k.db"), testMeta())
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	// Embedder returns 4 dims, config expects 3.
	emb := &fakeEmbedder{dim: 4}
	if _, err := Ingest(context.Background(), store, emb, testMeta(), []string{dataDir}, 4, nil); err == nil || !strings.Contains(err.Error(), "dimensions") {
		t.Fatalf("expected dimension error, got %v", err)
	}
	status, _ := store.Status()
	if status.Ready {
		t.Fatalf("store should stay empty after failed ingest: %+v", status)
	}
	empty := filepath.Join(dir, "empty")
	_ = os.MkdirAll(empty, 0o755)
	if _, err := Ingest(context.Background(), store, emb, testMeta(), []string{empty}, 4, nil); err == nil || !strings.Contains(err.Error(), "no .md") {
		t.Fatalf("expected no-documents error, got %v", err)
	}
}
