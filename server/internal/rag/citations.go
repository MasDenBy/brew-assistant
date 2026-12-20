package rag

import (
	"regexp"
	"strconv"
	"strings"
)

// RefusalPhrase is the canonical no-answer phrase (rag.REFUSAL_PHRASE).
const RefusalPhrase = "i don't have that information"

// IsRefusal reports whether the answer starts with the canonical refusal
// phrase. Only the first line is inspected; markdown prefixes and typographic
// apostrophes are normalized before matching.
func IsRefusal(text string) bool {
	stripped := strings.TrimSpace(text)
	if stripped == "" {
		return false
	}
	firstLine := strings.SplitN(stripped, "\n", 2)[0]
	firstLine = strings.TrimSuffix(firstLine, "\r")
	firstLine = strings.ToLower(strings.ReplaceAll(firstLine, "\u2019", "'"))
	firstLine = strings.TrimLeft(firstLine, "*#>- ")
	return strings.HasPrefix(firstLine, RefusalPhrase)
}

var citationRe = regexp.MustCompile(`\[(\d+(?:\s*,\s*\d+)*)\]`)

func parseCitation(marker string) []int {
	parts := strings.Split(marker, ",")
	nums := make([]int, 0, len(parts))
	for _, p := range parts {
		n, err := strconv.Atoi(strings.TrimSpace(p))
		if err == nil {
			nums = append(nums, n)
		}
	}
	return nums
}

func formatCitation(numbers []int) string {
	parts := make([]string, len(numbers))
	for i, n := range numbers {
		parts[i] = strconv.Itoa(n)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

// NormalizeCitations mirrors rag.normalize_citations, applied per paragraph
// block:
//   - collapse adjacent citations: "[2] [3]" -> "[2, 3]";
//   - remove duplicate citations within the same block;
//   - strip all citations from a canonical refusal phrase;
//   - preserve first-appearance order; never invent citations.
func NormalizeCitations(answer string) string {
	if answer == "" {
		return answer
	}
	blocks := strings.Split(answer, "\n\n")
	for i, block := range blocks {
		blocks[i] = processBlock(block)
	}
	return strings.Join(blocks, "\n\n")
}

func processBlock(block string) string {
	firstLine := ""
	if trimmed := strings.TrimSpace(block); trimmed != "" {
		line := strings.SplitN(trimmed, "\n", 2)[0]
		firstLine = strings.TrimSuffix(line, "\r")
	}
	cleanedFirst := strings.ToLower(strings.ReplaceAll(firstLine, "\u2019", "'"))
	cleanedFirst = strings.TrimLeft(cleanedFirst, "*#>- ")
	isRefusal := strings.HasPrefix(cleanedFirst, RefusalPhrase)

	// Pass 1: deduplicate and drop duplicate/refusal markers.
	seen := map[int]bool{}
	var fragments strings.Builder
	lastEnd := 0
	for _, loc := range citationRe.FindAllStringSubmatchIndex(block, -1) {
		start, end := loc[0], loc[1]
		numbers := parseCitation(block[loc[2]:loc[3]])
		before := block[lastEnd:start]
		if isRefusal {
			fragments.WriteString(before)
			lastEnd = end
			continue
		}
		kept := make([]int, 0, len(numbers))
		for _, n := range numbers {
			if !seen[n] {
				kept = append(kept, n)
				seen[n] = true
			}
		}
		if len(kept) > 0 {
			fragments.WriteString(before)
			fragments.WriteString(formatCitation(kept))
		} else {
			fragments.WriteString(strings.TrimRight(before, " "))
		}
		lastEnd = end
	}
	fragments.WriteString(block[lastEnd:])
	text := fragments.String()

	// Pass 2: collapse adjacent markers separated only by whitespace.
	var collapsed strings.Builder
	lastEnd = 0
	var prevNums []int
	hasPrev := false
	for _, loc := range citationRe.FindAllStringSubmatchIndex(text, -1) {
		start, end := loc[0], loc[1]
		between := text[lastEnd:start]
		nums := parseCitation(text[loc[2]:loc[3]])
		if hasPrev && strings.TrimSpace(between) == "" {
			mergedSet := map[int]bool{}
			merged := make([]int, 0, len(prevNums)+len(nums))
			for _, n := range prevNums {
				mergedSet[n] = true
				merged = append(merged, n)
			}
			for _, n := range nums {
				if !mergedSet[n] {
					mergedSet[n] = true
					merged = append(merged, n)
				}
			}
			// Replace the previous marker we wrote into collapsed.
			current := collapsed.String()
			lastMarker := strings.LastIndex(current, formatCitation(prevNums))
			if lastMarker >= 0 {
				collapsed.Reset()
				collapsed.WriteString(current[:lastMarker])
				collapsed.WriteString(formatCitation(merged))
			}
			prevNums = merged
		} else {
			collapsed.WriteString(between)
			collapsed.WriteString(formatCitation(nums))
			prevNums = nums
			hasPrev = true
		}
		lastEnd = end
	}
	collapsed.WriteString(text[lastEnd:])
	return collapsed.String()
}

// FinalizeAnswer applies citation normalization plus the never-render-silence
// guard (empty/whitespace answers fall back to the canonical refusal).
func FinalizeAnswer(raw string) string {
	answer := NormalizeCitations(raw)
	if strings.TrimSpace(answer) == "" {
		answer = "I don't have that information."
	}
	return answer
}
