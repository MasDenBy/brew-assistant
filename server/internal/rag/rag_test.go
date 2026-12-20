package rag

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"brew-assistant/server/internal/knowledge"
	"brew-assistant/server/internal/ollama"
)

func TestNormalizeCitations(t *testing.T) {
	cases := []struct {
		in, want string
	}{
		{"American IPA is hoppy [2] [3].", "American IPA is hoppy [2, 3]."},
		{"The ABV is 5% [1]. It uses Cascade [1].", "The ABV is 5% [1]. It uses Cascade."},
		{"Para one [1].\n\nPara two [1].", "Para one [1].\n\nPara two [1]."},
		{"I don't have that information. [1] does not provide the answer [2].", "I don't have that information.  does not provide the answer ."},
		{
			"American IPA is a hoppy, moderately strong ale [1]. It showcases citrus, floral, or resinous American hop varieties [1].",
			"American IPA is a hoppy, moderately strong ale [1]. It showcases citrus, floral, or resinous American hop varieties.",
		},
		{"A [1] [1]. B [2] [3]. C [1].", "A [1]. B [2, 3]. C."},
		{"A [3]. B [1]. C [3, 1].", "A [3]. B [1]. C."},
		{"Styles: [1, 2] [3].", "Styles: [1, 2, 3]."},
		{"Just a plain sentence.", "Just a plain sentence."},
		{"Hops:\n- Cascade [1]\n- Centennial [1]\n- Citra [2]", "Hops:\n- Cascade [1]\n- Centennial\n- Citra [2]"},
		{"A [1, 2] B [2, 3] C [4]", "A [1, 2] B [3] C [4]"},
		{"", ""},
	}
	for _, c := range cases {
		if got := NormalizeCitations(c.in); got != c.want {
			t.Errorf("NormalizeCitations(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

func TestIsRefusal(t *testing.T) {
	refusals := []string{
		"I don't have that information.",
		"I don't have that information",
		"I don't have that information.\n",
		"I DON'T HAVE THAT INFORMATION.",
		"I don\u2019t have that information.",
		"- I don't have that information.",
		"> I don't have that information.",
		"* **I don't have that information.**",
		"I don't have that information. The context documents cover beer styles and ingredients, but not wine.",
		"I don't have that information.\nTry asking about hops.",
	}
	for _, s := range refusals {
		if !IsRefusal(s) {
			t.Errorf("expected refusal: %q", s)
		}
	}
	notRefusals := []string{
		"The attenuation of WLP029 is 72% - 78%.",
		"Munich malt can be substituted with Vienna malt [1].",
		"If the documents lack an answer I reply \"I don't have that information\", but here the answer is present.",
		"Unlike a refusal such as I don't have that information, this answer grounds every claim.",
		"Sadly, I don't have that information.",
		"",
		"   \n  ",
	}
	for _, s := range notRefusals {
		if IsRefusal(s) {
			t.Errorf("unexpected refusal: %q", s)
		}
	}
	if RefusalPhrase != "i don't have that information" {
		t.Fatalf("RefusalPhrase = %q", RefusalPhrase)
	}
}

func TestFinalizeAnswer(t *testing.T) {
	cases := map[string]string{
		"":                                   "I don't have that information.",
		"   \n  ":                            "I don't have that information.",
		"Cascade is at 4.5-7% [1].":          "Cascade is at 4.5-7% [1].",
		"x [1] [1]":                          "x [1]",
		"I don't have that information. [2]": "I don't have that information. ",
	}
	for in, want := range cases {
		if got := FinalizeAnswer(in); got != want {
			t.Errorf("FinalizeAnswer(%q) = %q, want %q", in, got, want)
		}
	}
}

func makeHistory(turns, chars int) []HistoryTurn {
	out := make([]HistoryTurn, 0, turns)
	for i := 0; i < turns; i++ {
		role := "assistant"
		if i%2 == 0 {
			role = "user"
		}
		content := "turn" + string(rune('0'+i/10)) + string(rune('0'+i%10)) + strings.Repeat("x", chars)
		out = append(out, HistoryTurn{Role: role, Content: content})
	}
	return out
}

func TestTrimHistory(t *testing.T) {
	fit := makeHistory(3, 40)
	got := TrimHistory(fit, "short context", "hello", 2048, 64, 0)
	if !reflect.DeepEqual(got, fit) {
		t.Fatalf("history that fits was changed: %+v", got)
	}
	long := makeHistory(10, 800)
	got = TrimHistory(long, strings.Repeat("x", 200), strings.Repeat("hello", 20), 2048, 64, 0)
	if len(got) >= len(long) || len(got) == 0 {
		t.Fatalf("long history not trimmed: %d", len(got))
	}
	if !reflect.DeepEqual(got, long[len(long)-len(got):]) {
		t.Fatal("kept suffix does not match newest turns")
	}
	first := []HistoryTurn{{Role: "user", Content: "first " + strings.Repeat(" ", 1)}, {Role: "assistant", Content: strings.Repeat("answer ", 200)}}
	got = TrimHistory(first, "context", "follow-up", 2048, 64, 0)
	if len(got) == 0 || got[0] != first[0] {
		t.Fatalf("first small user message should be kept: %+v", got)
	}
	big := []HistoryTurn{{Role: "user", Content: strings.Repeat("first ", 400)}, {Role: "assistant", Content: "small"}, {Role: "user", Content: "latest question"}}
	got = TrimHistory(big, "ctx", "q", 1024, 32, 0)
	if got[len(got)-1] != big[len(big)-1] {
		t.Fatalf("newest turn must be kept: %+v", got)
	}
	for _, h := range got {
		if h == big[0] {
			t.Fatal("oversized first turn should be dropped")
		}
	}
	capped := TrimHistory(makeHistory(10, 20), "", "hi", 4096, 64, 3)
	if len(capped) != 3 || !reflect.DeepEqual(capped, makeHistory(10, 20)[7:]) {
		t.Fatalf("max_history_turns cap wrong: %+v", capped)
	}
	if len(TrimHistory(makeHistory(4, 20), "", "hi", 4096, 64, 0)) != 4 {
		t.Fatal("max_history_turns 0 should disable the cap")
	}
	if got := TrimHistory(nil, "ctx", "q", 512, 0, 0); len(got) != 0 {
		t.Fatalf("empty history returned %+v", got)
	}
}

func TestSystemPromptMatchesPythonReference(t *testing.T) {
	want, err := os.ReadFile(filepath.Join("testdata", "python_system_prompt.txt"))
	if err != nil {
		t.Fatal(err)
	}
	if SystemPrompt != string(want) {
		t.Fatal("embedded SystemPrompt differs from the Python reference prompt")
	}
}

func TestMessagesMatchPythonGolden(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("testdata", "python_messages_golden.json"))
	if err != nil {
		t.Fatal(err)
	}
	var golden struct {
		Messages []ollama.Message `json:"messages"`
	}
	if err := json.Unmarshal(raw, &golden); err != nil {
		t.Fatal(err)
	}
	docs := []knowledge.Chunk{
		{Source: "ingredients/hop-cascade.md", Type: "hop", Title: "Cascade Hops", Content: "# Cascade Hops\n\nAlpha acid: 4.5-7.0%"},
		{Source: "bjcp/18b-american-pale-ale.md", Type: "bjcp_style", Title: "18B American Pale Ale", Content: "# 18B American Pale Ale\n\nIBU: 30-50"},
	}
	history := []HistoryTurn{
		{Role: "user", Content: "Tell me about Cascade hops."},
		{Role: "assistant", Content: "Cascade is an American aroma hop [1]."},
	}
	got := BuildMessages("Can I substitute Cascade hops?", history, docs, 16384, 1638, 10)
	if !reflect.DeepEqual(got, golden.Messages) {
		for i := range golden.Messages {
			if i >= len(got) || got[i] != golden.Messages[i] {
				t.Fatalf("message %d differs:\n got=%+v\nwant=%+v", i, safeMsg(got, i), golden.Messages[i])
			}
		}
		t.Fatalf("message count got=%d want=%d", len(got), len(golden.Messages))
	}
}

func safeMsg(s []ollama.Message, i int) any {
	if i < 0 || i >= len(s) {
		return nil
	}
	return s[i]
}

func TestFormatContextAndGuideline(t *testing.T) {
	docs := []knowledge.Chunk{
		{Source: "bjcp\\1a-american-light-lager.md", Type: "bjcp_style", Title: "1A American Light Lager", Content: "Body"},
		{Source: "ingredients/hop-cascade.md", Type: "hop", Title: "Cascade", Content: "Hop body"},
	}
	got := FormatContext(docs)
	want := "[1] source: bjcp/1a-american-light-lager.md (type: bjcp_style, guideline: BJCP)\nBody\n\n[2] source: ingredients/hop-cascade.md (type: hop)\nHop body"
	if got != want {
		t.Fatalf("FormatContext mismatch:\ngot:  %q\nwant: %q", got, want)
	}
	if empty := FormatContext(nil); empty != "(no relevant documents retrieved)" {
		t.Fatalf("empty context = %q", empty)
	}
	sources := DocsToSources(docs)
	if sources[0].Guideline == nil || *sources[0].Guideline != "BJCP" || sources[1].Guideline != nil {
		t.Fatalf("guidelines wrong: %+v", sources)
	}
	if sources[0].Source != "bjcp/1a-american-light-lager.md" {
		t.Fatalf("source not normalized: %q", sources[0].Source)
	}
}

func TestNormalizeScope(t *testing.T) {
	if got := NormalizeScope(nil); got != nil {
		t.Fatalf("nil scope -> %v", got)
	}
	if got := NormalizeScope([]string{"", "  "}); got != nil {
		t.Fatalf("empty scope -> %v", got)
	}
	got := NormalizeScope([]string{"hop", "malt", "hop", " "})
	want := []string{"hop", "malt"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("NormalizeScope = %v, want %v", got, want)
	}
}
