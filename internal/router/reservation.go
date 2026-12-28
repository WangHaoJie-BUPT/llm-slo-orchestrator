package router

import (
	"bytes"
	"container/list"
	"encoding/json"
	"time"

	"github.com/bupt20220407/llm-slo-orchestrator/internal/api"
	"github.com/bupt20220407/llm-slo-orchestrator/internal/picker"
)

const maxPrefixHints = 4096

// Prefix hints are guarded by Handler.routeMu. Endpoint epochs invalidate entries
// after a failed health check crosses the removal threshold.
type prefixHints struct {
	entries map[prefixKey]*list.Element
	recent  list.List
}

type prefixKey struct{ model, tenant, prefix string }

type prefixHint struct {
	key     prefixKey
	target  *target
	epoch   uint64
	expires time.Time
}

func (hints *prefixHints) remove(element *list.Element) {
	delete(hints.entries, element.Value.(prefixHint).key)
	hints.recent.Remove(element)
}

func (hints *prefixHints) lookup(key prefixKey, now time.Time) *target {
	element := hints.entries[key]
	if element == nil {
		return nil
	}
	hint := element.Value.(prefixHint)
	if !now.Before(hint.expires) || hint.epoch != hint.target.cacheEpoch {
		hints.remove(element)
		return nil
	}
	hints.recent.MoveToFront(element)
	return hint.target
}

func (hints *prefixHints) remember(hint prefixHint) {
	if hints.entries == nil {
		hints.entries = make(map[prefixKey]*list.Element)
	}
	if previous := hints.entries[hint.key]; previous != nil {
		hints.remove(previous)
	}
	if len(hints.entries) == maxPrefixHints {
		hints.remove(hints.recent.Back())
	}
	hints.entries[hint.key] = hints.recent.PushFront(hint)
}

type attemptReservation struct {
	handler      *Handler
	target       *target
	prefill      int64
	key          prefixKey
	epoch        uint64
	ttl          time.Duration
	firstContent bool
	line         []byte
	skipLine     bool
}

func (h *Handler) reserve(req api.Request, generation uint64, policy api.Policy, selectedPicker picker.Picker, exclude string) (api.Decision, *attemptReservation, error) {
	h.routeMu.Lock()
	defer h.routeMu.Unlock()
	snapshot := h.snapshot(generation)
	key := prefixKey{model: req.Model, tenant: req.Tenant, prefix: req.PrefixKey}
	useHint := policy.PrefixHintTTL > 0 && req.PrefixKey != "" && req.Model == policy.Model
	var hinted *target
	if useHint {
		hinted = h.prefixes.lookup(key, snapshot.CollectedAt)
	}
	for index := range snapshot.Endpoints {
		endpoint := &snapshot.Endpoints[index]
		if endpoint.ID == exclude {
			endpoint.Healthy = false
		}
		if hinted != nil && endpoint.ID == hinted.config.ID {
			endpoint.PrefixAffinity = 1
		}
	}
	decision, err := selectedPicker.Pick(req, snapshot, policy)
	if err != nil || decision.Admission == "reject" {
		return decision, nil, err
	}
	selected := h.targets[decision.SelectedEndpoint]
	state := &attemptReservation{handler: h, target: selected, key: key, epoch: selected.cacheEpoch}
	if useHint {
		state.ttl = policy.PrefixHintTTL
	}
	selected.outstanding.Add(1)
	if policy.PrefillTokenPenaltyPerK > 0 {
		state.prefill = int64(req.PromptTokens)
		selected.prefillTokens.Add(state.prefill)
	}
	return decision, state, nil
}

func (state *attemptReservation) releasePrefill() {
	if state.prefill > 0 {
		state.target.prefillTokens.Add(-state.prefill)
		state.prefill = 0
	}
}

func (state *attemptReservation) finish() {
	state.releasePrefill()
	state.target.outstanding.Add(-1)
}

// Inspect the first OpenAI completion delta while forwarding the original bytes.
// Ignore oversized lines so observing the stream stays bounded.
func (state *attemptReservation) observe(chunk []byte) {
	if state.firstContent || (state.prefill == 0 && state.ttl == 0) {
		return
	}
	for len(chunk) > 0 {
		line, rest, complete := bytes.Cut(chunk, []byte{'\n'})
		chunk = rest
		if len(state.line)+len(line) > 64<<10 {
			state.skipLine = true
		}
		if !state.skipLine {
			state.line = append(state.line, line...)
		}
		if !complete {
			return
		}
		firstContent := !state.skipLine && generatedContent(state.line)
		state.line = state.line[:0]
		state.skipLine = false
		if firstContent {
			state.firstContent = true
			state.releasePrefill()
			if state.ttl > 0 {
				state.handler.routeMu.Lock()
				if state.epoch == state.target.cacheEpoch && state.target.healthy.Load() {
					state.handler.prefixes.remember(prefixHint{state.key, state.target, state.epoch, time.Now().Add(state.ttl)})
				}
				state.handler.routeMu.Unlock()
			}
			return
		}
	}
}

func generatedContent(line []byte) bool {
	data, ok := bytes.CutPrefix(line, []byte("data:"))
	if !ok {
		return false
	}
	var event struct {
		Choices []struct {
			Delta struct {
				Content          string
				Reasoning        string
				ReasoningContent string `json:"reasoning_content"`
			} `json:"delta"`
		} `json:"choices"`
	}
	if json.Unmarshal(data, &event) != nil {
		return false
	}
	for _, choice := range event.Choices {
		if choice.Delta.Content != "" || choice.Delta.Reasoning != "" || choice.Delta.ReasoningContent != "" {
			return true
		}
	}
	return false
}
