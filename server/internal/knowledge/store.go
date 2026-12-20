package knowledge

import (
	"context"
	"database/sql"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"
)

// Meta is the embedding-model metadata contract stored with every knowledge
// build: model name, vector dimension, and the knowledge-store generation ID.
// Templates are runtime embedding-input settings (not persisted; changing
// them requires bumping generation_id like a model change).
type Meta struct {
	EmbeddingModel string         `json:"embedding_model"`
	Dimensions     int            `json:"dimensions"`
	GenerationID   string         `json:"generation_id"`
	Templates      EmbedTemplates `json:"-"`
}

func (m Meta) equal(other Meta) bool {
	return m.EmbeddingModel == other.EmbeddingModel &&
		m.Dimensions == other.Dimensions &&
		m.GenerationID == other.GenerationID
}

// EffectiveTemplates returns the configured templates with defaults filled.
func (m Meta) EffectiveTemplates() EmbedTemplates {
	t := m.Templates
	if strings.TrimSpace(t.QueryTemplate) == "" {
		t.QueryTemplate = DefaultQueryTemplate
	}
	if strings.TrimSpace(t.DocumentTemplate) == "" {
		t.DocumentTemplate = DefaultDocumentTemplate
	}
	return t
}

// Errors returned by the knowledge store.
var ErrNoKnowledge = errors.New("knowledge store is empty; run ingestion first")

// MetadataMismatchError means the active store was built with different
// embedding-model metadata than the current configuration.
type MetadataMismatchError struct {
	Stored   Meta
	Expected Meta
}

func (e *MetadataMismatchError) Error() string {
	return fmt.Sprintf(
		"knowledge store metadata mismatch: stored model=%q dimensions=%d generation=%q, configured model=%q dimensions=%d generation=%q; re-run ingestion with the configured embedding model",
		e.Stored.EmbeddingModel, e.Stored.Dimensions, e.Stored.GenerationID,
		e.Expected.EmbeddingModel, e.Expected.Dimensions, e.Expected.GenerationID,
	)
}

// BuildInfo describes one persisted knowledge build.
type BuildInfo struct {
	BuildID        int64  `json:"build_id"`
	EmbeddingModel string `json:"embedding_model"`
	Dimensions     int    `json:"dimensions"`
	GenerationID   string `json:"generation_id"`
	CreatedAt      string `json:"created_at"`
	ChunkCount     int    `json:"chunk_count"`
}

func (b BuildInfo) meta() Meta {
	return Meta{EmbeddingModel: b.EmbeddingModel, Dimensions: b.Dimensions, GenerationID: b.GenerationID}
}

// Status is the bootstrap-safe view of the knowledge store.
type Status struct {
	Ready          bool           `json:"ready"`
	Reason         string         `json:"reason,omitempty"`
	BuildID        int64          `json:"build_id,omitempty"`
	EmbeddingModel string         `json:"embedding_model"`
	Dimensions     int            `json:"dimensions"`
	GenerationID   string         `json:"generation_id"`
	ChunkCount     int            `json:"chunk_count"`
	TypeCounts     map[string]int `json:"type_counts"`
	CreatedAt      string         `json:"created_at,omitempty"`
}

// ScoredChunk is one retrieval hit.
type ScoredChunk struct {
	Chunk Chunk
	Score float64
}

type snapshot struct {
	buildID int64
	meta    Meta
	chunks  []Chunk
	vectors [][]float32
	norms   []float64
}

// Store persists chunks and vectors in SQLite and searches them with exact
// cosine similarity. Builds are replaced atomically; retrieval uses a
// snapshot so an in-flight turn keeps seeing the build it started with.
type Store struct {
	path     string
	db       *sql.DB
	expected Meta

	mu   sync.RWMutex
	snap *snapshot
}

const storeSchema = `
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS builds(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  embedding_model TEXT NOT NULL,
  dimensions INTEGER NOT NULL,
  generation_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  chunk_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks(
  build_id INTEGER NOT NULL REFERENCES builds(id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL,
  source TEXT NOT NULL,
  type TEXT NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  metadata_json TEXT NOT NULL,
  vector BLOB NOT NULL,
  PRIMARY KEY(build_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_chunks_build_type ON chunks(build_id, type);
`

// Open opens (creating if needed) the knowledge database and validates the
// schema. expected is the configured embedding-model metadata contract.
func Open(path string, expected Meta) (*Store, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(abs), 0o755); err != nil {
		return nil, fmt.Errorf("create knowledge db dir: %w", err)
	}
	db, err := sql.Open("sqlite", abs)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if _, err := db.Exec(`PRAGMA journal_mode=WAL`); err != nil {
		db.Close()
		return nil, fmt.Errorf("knowledge pragma journal_mode: %w", err)
	}
	if _, err := db.Exec(`PRAGMA busy_timeout=5000`); err != nil {
		db.Close()
		return nil, err
	}
	if _, err := db.Exec(`PRAGMA foreign_keys=ON`); err != nil {
		db.Close()
		return nil, err
	}
	if _, err := db.Exec(storeSchema); err != nil {
		db.Close()
		return nil, fmt.Errorf("init knowledge schema: %w", err)
	}
	return &Store{path: abs, db: db, expected: expected}, nil
}

// Close closes the database.
func (s *Store) Close() error {
	return s.db.Close()
}

// Path returns the resolved database path.
func (s *Store) Path() string { return s.path }

func nowISO() string {
	return time.Now().UTC().Format(time.RFC3339Nano)
}

func (s *Store) activeBuildID() (int64, bool, error) {
	var val string
	err := s.db.QueryRow(`SELECT value FROM meta WHERE key='active_build'`).Scan(&val)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	var id int64
	if _, err := fmt.Sscanf(val, "%d", &id); err != nil || id <= 0 {
		return 0, false, fmt.Errorf("invalid active_build value %q", val)
	}
	return id, true, nil
}

// ActiveBuild returns the active build row, or ErrNoKnowledge when none exists.
func (s *Store) ActiveBuild() (*BuildInfo, error) {
	id, ok, err := s.activeBuildID()
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, ErrNoKnowledge
	}
	var b BuildInfo
	err = s.db.QueryRow(
		`SELECT id, embedding_model, dimensions, generation_id, created_at, chunk_count FROM builds WHERE id=?`, id,
	).Scan(&b.BuildID, &b.EmbeddingModel, &b.Dimensions, &b.GenerationID, &b.CreatedAt, &b.ChunkCount)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, ErrNoKnowledge
	}
	if err != nil {
		return nil, err
	}
	return &b, nil
}

// Status reports readiness (metadata compatibility included) for bootstrap.
func (s *Store) Status() (Status, error) {
	status := Status{
		EmbeddingModel: s.expected.EmbeddingModel,
		Dimensions:     s.expected.Dimensions,
		GenerationID:   s.expected.GenerationID,
		TypeCounts:     map[string]int{},
	}
	b, err := s.ActiveBuild()
	if errors.Is(err, ErrNoKnowledge) {
		status.Reason = "not_ingested"
		return status, nil
	}
	if err != nil {
		return status, err
	}
	status.BuildID = b.BuildID
	status.ChunkCount = b.ChunkCount
	status.CreatedAt = b.CreatedAt
	status.EmbeddingModel = b.EmbeddingModel
	status.Dimensions = b.Dimensions
	status.GenerationID = b.GenerationID
	counts, err := s.typeCounts(b.BuildID)
	if err != nil {
		return status, err
	}
	status.TypeCounts = counts
	if !b.meta().equal(s.expected) {
		status.Ready = false
		status.Reason = (&MetadataMismatchError{Stored: b.meta(), Expected: s.expected}).Error()
		return status, nil
	}
	status.Ready = true
	return status, nil
}

func (s *Store) typeCounts(buildID int64) (map[string]int, error) {
	rows, err := s.db.Query(`SELECT type, COUNT(*) FROM chunks WHERE build_id=? GROUP BY type`, buildID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	counts := map[string]int{}
	for rows.Next() {
		var typ string
		var n int
		if err := rows.Scan(&typ, &n); err != nil {
			return nil, err
		}
		counts[typ] = n
	}
	return counts, rows.Err()
}

// ReplaceBuild atomically stores a complete new build and makes it active.
// The previous build is removed in the same transaction; retrieval snapshots
// already loaded by in-flight turns stay valid in memory.
func (s *Store) ReplaceBuild(ctx context.Context, meta Meta, chunks []Chunk, vectors [][]float32) (BuildInfo, error) {
	if len(chunks) != len(vectors) {
		return BuildInfo{}, fmt.Errorf("chunks/vectors length mismatch: %d vs %d", len(chunks), len(vectors))
	}
	if meta.EmbeddingModel == "" || meta.Dimensions <= 0 || meta.GenerationID == "" {
		return BuildInfo{}, fmt.Errorf("invalid embedding metadata: %+v", meta)
	}
	for i, v := range vectors {
		if len(v) != meta.Dimensions {
			return BuildInfo{}, fmt.Errorf("vector %d has %d dimensions, expected %d", i, len(v), meta.Dimensions)
		}
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return BuildInfo{}, err
	}
	defer tx.Rollback()
	created := nowISO()
	res, err := tx.ExecContext(ctx,
		`INSERT INTO builds(embedding_model, dimensions, generation_id, created_at, chunk_count) VALUES(?,?,?,?,?)`,
		meta.EmbeddingModel, meta.Dimensions, meta.GenerationID, created, len(chunks),
	)
	if err != nil {
		return BuildInfo{}, fmt.Errorf("insert build: %w", err)
	}
	buildID, err := res.LastInsertId()
	if err != nil {
		return BuildInfo{}, err
	}
	stmt, err := tx.PrepareContext(ctx,
		`INSERT INTO chunks(build_id, ordinal, source, type, title, content, metadata_json, vector) VALUES(?,?,?,?,?,?,?,?)`,
	)
	if err != nil {
		return BuildInfo{}, err
	}
	defer stmt.Close()
	for i, ch := range chunks {
		metaJSON := MarshalMetadata(ch.Metadata())
		if _, err := stmt.ExecContext(ctx, buildID, i, ch.Source, ch.Type, ch.Title, ch.Content, metaJSON, encodeVector(vectors[i])); err != nil {
			return BuildInfo{}, fmt.Errorf("insert chunk %d: %w", i, err)
		}
	}
	if _, err := tx.ExecContext(ctx,
		`INSERT INTO meta(key, value) VALUES('active_build', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value`,
		fmt.Sprintf("%d", buildID),
	); err != nil {
		return BuildInfo{}, fmt.Errorf("activate build: %w", err)
	}
	if _, err := tx.ExecContext(ctx, `DELETE FROM builds WHERE id <> ?`, buildID); err != nil {
		return BuildInfo{}, fmt.Errorf("delete old builds: %w", err)
	}
	if err := tx.Commit(); err != nil {
		return BuildInfo{}, err
	}
	s.mu.Lock()
	s.snap = nil
	s.mu.Unlock()
	return BuildInfo{
		BuildID:        buildID,
		EmbeddingModel: meta.EmbeddingModel,
		Dimensions:     meta.Dimensions,
		GenerationID:   meta.GenerationID,
		CreatedAt:      created,
		ChunkCount:     len(chunks),
	}, nil
}

func encodeVector(vec []float32) []byte {
	buf := make([]byte, 4*len(vec))
	for i, v := range vec {
		binary.LittleEndian.PutUint32(buf[i*4:], math.Float32bits(v))
	}
	return buf
}

func decodeVector(buf []byte) ([]float32, error) {
	if len(buf)%4 != 0 {
		return nil, fmt.Errorf("invalid vector byte length %d", len(buf))
	}
	out := make([]float32, len(buf)/4)
	for i := range out {
		out[i] = math.Float32frombits(binary.LittleEndian.Uint32(buf[i*4:]))
	}
	return out, nil
}

// snapshot returns the active build's chunks/vectors, validating metadata
// against the configured contract. Cached until the next ReplaceBuild.
func (s *Store) snapshot() (*snapshot, error) {
	s.mu.RLock()
	if s.snap != nil {
		snap := s.snap
		s.mu.RUnlock()
		return snap, nil
	}
	s.mu.RUnlock()

	s.mu.Lock()
	defer s.mu.Unlock()
	if s.snap != nil {
		return s.snap, nil
	}
	build, err := s.ActiveBuild()
	if err != nil {
		return nil, err
	}
	if !build.meta().equal(s.expected) {
		return nil, &MetadataMismatchError{Stored: build.meta(), Expected: s.expected}
	}
	rows, err := s.db.Query(
		`SELECT source, type, title, content, metadata_json, vector FROM chunks WHERE build_id=? ORDER BY ordinal`,
		build.BuildID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	snap := &snapshot{buildID: build.BuildID, meta: build.meta()}
	for rows.Next() {
		var source, typ, title, content, metaJSON string
		var blob []byte
		if err := rows.Scan(&source, &typ, &title, &content, &metaJSON, &blob); err != nil {
			return nil, err
		}
		vec, err := decodeVector(blob)
		if err != nil {
			return nil, err
		}
		if len(vec) != build.Dimensions {
			return nil, fmt.Errorf("stored vector dimension %d != build dimension %d", len(vec), build.Dimensions)
		}
		extra := map[string]any{}
		if metaJSON != "" {
			_ = json.Unmarshal([]byte(metaJSON), &extra)
		}
		// source/type/title/content are authoritative columns.
		delete(extra, "source")
		delete(extra, "type")
		delete(extra, "title")
		ch := Chunk{Source: source, Type: typ, Title: title, Content: content, Extra: extra}
		snap.chunks = append(snap.chunks, ch)
		norm := float64(0)
		for _, x := range vec {
			norm += float64(x) * float64(x)
		}
		snap.vectors = append(snap.vectors, vec)
		snap.norms = append(snap.norms, math.Sqrt(norm))
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	s.snap = snap
	return snap, nil
}

// Search performs exact cosine similarity over the active build, optionally
// filtered to the given entity types. Results are sorted by descending score
// with ties broken by store order.
func (s *Store) Search(queryVec []float32, k int, types []string) ([]ScoredChunk, error) {
	if k <= 0 {
		k = 1
	}
	snap, err := s.snapshot()
	if err != nil {
		return nil, err
	}
	if len(queryVec) != snap.meta.Dimensions {
		return nil, fmt.Errorf("query vector has %d dimensions, store expects %d", len(queryVec), snap.meta.Dimensions)
	}
	qnorm := float64(0)
	for _, x := range queryVec {
		qnorm += float64(x) * float64(x)
	}
	qnorm = math.Sqrt(qnorm)
	allowed := map[string]bool{}
	for _, t := range types {
		if t != "" {
			allowed[t] = true
		}
	}
	type hit struct {
		idx   int
		score float64
	}
	hits := make([]hit, 0, len(snap.chunks))
	for i, ch := range snap.chunks {
		if len(allowed) > 0 && !allowed[ch.Type] {
			continue
		}
		dot := float64(0)
		vec := snap.vectors[i]
		for j := range vec {
			dot += float64(queryVec[j]) * float64(vec[j])
		}
		score := 0.0
		if qnorm > 0 && snap.norms[i] > 0 {
			score = dot / (qnorm * snap.norms[i])
		}
		hits = append(hits, hit{idx: i, score: score})
	}
	sort.SliceStable(hits, func(i, j int) bool { return hits[i].score > hits[j].score })
	if len(hits) > k {
		hits = hits[:k]
	}
	out := make([]ScoredChunk, 0, len(hits))
	for _, h := range hits {
		out = append(out, ScoredChunk{Chunk: snap.chunks[h.idx], Score: h.score})
	}
	return out, nil
}

// ChunkCount returns the active build's stored chunk count (without metadata
// compatibility enforcement; used by ingest reporting).
func (s *Store) ChunkCount() (int, error) {
	b, err := s.ActiveBuild()
	if err != nil {
		return 0, err
	}
	return b.ChunkCount, nil
}
