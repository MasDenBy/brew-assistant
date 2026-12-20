package api

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"net/http"
	"sync"
	"time"

	"brew-assistant/server/internal/knowledge"
)

// IngestJob is the status snapshot of one background re-ingest.
type IngestJob struct {
	JobID         string                 `json:"job_id"`
	Status        string                 `json:"status"` // running | completed | failed
	Stage         string                 `json:"stage"`
	ProgressDone  int                    `json:"progress_done"`
	ProgressTotal int                    `json:"progress_total"`
	StartedAt     string                 `json:"started_at"`
	FinishedAt    string                 `json:"finished_at,omitempty"`
	Stats         *knowledge.IngestStats `json:"stats,omitempty"`
	Error         string                 `json:"error,omitempty"`
}

func (j IngestJob) clone() IngestJob {
	if j.Stats != nil {
		st := *j.Stats
		j.Stats = &st
	}
	return j
}

// JobManager tracks background ingest jobs (in memory, one server process).
type JobManager struct {
	mu      sync.Mutex
	jobs    map[string]*IngestJob
	running string
}

// NewJobManager returns an empty manager.
func NewJobManager() *JobManager {
	return &JobManager{jobs: map[string]*IngestJob{}}
}

func newJobID() string {
	buf := make([]byte, 8)
	if _, err := rand.Read(buf); err != nil {
		return fmt.Sprintf("job-%d", time.Now().UnixNano())
	}
	return hex.EncodeToString(buf)
}

func jobNow() string {
	return time.Now().UTC().Format(time.RFC3339Nano)
}

// Start launches one background ingest job. Returns (existing, true) when a
// job is already running.
func (m *JobManager) Start(run func(jobID string, progress func(stage string, done, total int)) (knowledge.IngestStats, error)) (IngestJob, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.running != "" {
		if job, ok := m.jobs[m.running]; ok {
			return job.clone(), true
		}
	}
	id := newJobID()
	for _, exists := m.jobs[id]; exists; _, exists = m.jobs[id] {
		id = newJobID()
	}
	job := &IngestJob{
		JobID:     id,
		Status:    "running",
		Stage:     "starting",
		StartedAt: jobNow(),
	}
	m.jobs[id] = job
	m.running = id
	go func() {
		progress := func(stage string, done, total int) {
			m.mu.Lock()
			defer m.mu.Unlock()
			if j, ok := m.jobs[id]; ok {
				j.Stage = stage
				j.ProgressDone = done
				j.ProgressTotal = total
			}
		}
		stats, err := run(id, progress)
		m.mu.Lock()
		defer m.mu.Unlock()
		j, ok := m.jobs[id]
		if !ok {
			m.running = ""
			return
		}
		j.FinishedAt = jobNow()
		if err != nil {
			j.Status = "failed"
			j.Error = err.Error()
		} else {
			j.Status = "completed"
			j.Stage = "completed"
			st := stats
			j.Stats = &st
			j.ProgressDone = st.Chunks
			j.ProgressTotal = st.Chunks
		}
		if m.running == id {
			m.running = ""
		}
	}()
	return job.clone(), false
}

// Get returns a snapshot of one job.
func (m *JobManager) Get(id string) (IngestJob, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	job, ok := m.jobs[id]
	if !ok {
		return IngestJob{}, false
	}
	return job.clone(), true
}

func (s *Server) runIngestJob(jobID string, progress func(stage string, done, total int)) (knowledge.IngestStats, error) {
	meta := knowledge.Meta{
		EmbeddingModel: s.Cfg.Knowledge.EmbeddingModel,
		Dimensions:     s.Cfg.Knowledge.EmbeddingDimensions,
		GenerationID:   s.Cfg.Knowledge.GenerationID,
	}
	// Background job is not tied to the HTTP request context.
	return knowledge.Ingest(
		context.Background(),
		s.Knowledge,
		s.Ollama,
		meta,
		s.Cfg.DataDirs,
		s.Cfg.Knowledge.BatchSize,
		progress,
	)
}

func (s *Server) handleStartIngest(w http.ResponseWriter, r *http.Request) {
	job, already := s.Jobs.Start(s.runIngestJob)
	status := http.StatusAccepted
	if already {
		status = http.StatusConflict
		writeJSON(w, status, map[string]any{
			"code": "ingest_in_progress",
			"job":  job,
		})
		return
	}
	writeJSON(w, status, job)
}

func (s *Server) handleIngestStatus(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("jobId")
	job, ok := s.Jobs.Get(id)
	if !ok {
		writeError(w, http.StatusNotFound, "ingest_job_not_found", "ingest job not found")
		return
	}
	writeJSON(w, http.StatusOK, job)
}
