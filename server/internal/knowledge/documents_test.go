package knowledge

import (
	"encoding/json"
	"encoding/xml"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

type goldenChunk struct {
	Source  string         `json:"source"`
	Type    string         `json:"type"`
	Title   string         `json:"title"`
	Content string         `json:"content"`
	Extra   map[string]any `json:"extra"`
}

type goldenFile struct {
	Docs   []goldenChunk `json:"docs"`
	Chunks []goldenChunk `json:"chunks"`
	NSplit int           `json:"n_split"`
}

func fixtureDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.Abs(filepath.Join("..", "..", "..", "tests", "data"))
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

func toGolden(chunks []Chunk) []goldenChunk {
	out := make([]goldenChunk, 0, len(chunks))
	for _, c := range chunks {
		extra := map[string]any{}
		for k, v := range c.Extra {
			extra[k] = v
		}
		if len(extra) == 0 {
			extra = nil
		}
		out = append(out, goldenChunk{Source: c.Source, Type: c.Type, Title: c.Title, Content: c.Content, Extra: extra})
	}
	return out
}

func normalizeGolden(chunks []goldenChunk) []goldenChunk {
	for i := range chunks {
		if len(chunks[i].Extra) == 0 {
			chunks[i].Extra = nil
		}
	}
	return chunks
}

func TestFixturesMatchPythonGolden(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("testdata", "python_fixtures_golden.json"))
	if err != nil {
		t.Fatal(err)
	}
	var golden goldenFile
	if err := json.Unmarshal(raw, &golden); err != nil {
		t.Fatal(err)
	}
	dir := fixtureDir(t)
	docs, warnings := LoadDocuments([]string{dir})
	if len(warnings) != 0 {
		t.Fatalf("unexpected warnings: %v", warnings)
	}
	// Round-trip Go extras through JSON so int/float types compare like JSON.
	gotDocs := roundTrip(t, toGolden(docs))
	golden.Docs = normalizeGolden(golden.Docs)
	if !reflect.DeepEqual(gotDocs, golden.Docs) {
		// Find first mismatch for a useful diagnostic.
		for i := range golden.Docs {
			if i >= len(gotDocs) || !reflect.DeepEqual(gotDocs[i], golden.Docs[i]) {
				if i < len(gotDocs) && gotDocs[i].Content != golden.Docs[i].Content {
					a, b := gotDocs[i].Content, golden.Docs[i].Content
					pos := 0
					for pos < len(a) && pos < len(b) && a[pos] == b[pos] {
						pos++
					}
					lo := pos - 20
					if lo < 0 {
						lo = 0
					}
					hi := pos + 20
					if hi > len(a) {
						hi = len(a)
					}
					hiB := pos + 20
					if hiB > len(b) {
						hiB = len(b)
					}
					t.Fatalf("doc %d content differs at byte %d (len got=%d want=%d)\n got[%d:%d]=%q\nwant[%d:%d]=%q",
						i, pos, len(a), len(b), lo, hi, a[lo:hi], lo, hiB, b[lo:hiB])
				}
				t.Fatalf("doc %d mismatch:\n got: %+v\nwant: %+v", i, safeAt(gotDocs, i), safeAt(golden.Docs, i))
			}
		}
		t.Fatalf("docs length mismatch: got %d want %d", len(gotDocs), len(golden.Docs))
	}
	chunks, nSplit := ChunkDocuments(docs)
	if nSplit != golden.NSplit {
		t.Fatalf("n_split = %d, want %d", nSplit, golden.NSplit)
	}
	gotChunks := roundTrip(t, toGolden(chunks))
	goldenChunks := normalizeGolden(golden.Chunks)
	if !reflect.DeepEqual(gotChunks, goldenChunks) {
		for i := range goldenChunks {
			if i >= len(gotChunks) || !reflect.DeepEqual(gotChunks[i], goldenChunks[i]) {
				t.Fatalf("chunk %d mismatch:\n got: %+v\nwant: %+v", i, safeAt(gotChunks, i), safeAt(goldenChunks, i))
			}
		}
		t.Fatalf("chunks length mismatch: got %d want %d", len(gotChunks), len(goldenChunks))
	}
}

func roundTrip[T any](t *testing.T, v T) T {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	var out T
	if err := json.Unmarshal(data, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

func safeAt[T any](s []T, i int) any {
	if i < 0 || i >= len(s) {
		return nil
	}
	return s[i]
}

func TestNeverSplitGuardAndSplitting(t *testing.T) {
	bigRecipe := Chunk{Source: "recipes/big.xml", Type: "recipe", Title: "big", Content: strings.Repeat("x", 5000)}
	bigStyle := Chunk{Source: "styles/big.md", Type: "style", Title: "big", Content: strings.Repeat("y", 5000)}
	out, splitCount := ChunkDocuments([]Chunk{bigRecipe, bigStyle})
	recipeParts, styleParts := 0, 0
	for _, c := range out {
		if c.Type == "recipe" {
			recipeParts++
			if len([]rune(c.Content)) > MaxEntityChars || !strings.HasSuffix(c.Content, TruncationNote) {
				t.Fatalf("recipe guard failed: len=%d", len(c.Content))
			}
			if c.Extra["truncated"] != true || c.Extra["chars"] != 5000 {
				t.Fatalf("recipe metadata wrong: %v", c.Extra)
			}
		}
		if c.Type == "style" {
			styleParts++
		}
	}
	if recipeParts != 1 {
		t.Fatalf("oversized recipe was split into %d", recipeParts)
	}
	if styleParts <= 1 {
		t.Fatalf("oversized style doc should split, got %d", styleParts)
	}
	if splitCount != 1 {
		t.Fatalf("split count = %d, want 1", splitCount)
	}
}

func TestCapEntitySectionBoundaryAndFallback(t *testing.T) {
	body := strings.Repeat("z", 2000) + "\n## Second section\n\n" + strings.Repeat("b", 3000)
	text, capped := CapEntityText(body)
	if !capped {
		t.Fatal("expected capped")
	}
	if len([]rune(text)) > MaxEntityChars || !strings.HasSuffix(text, TruncationNote) {
		t.Fatalf("bad cap length %d", len([]rune(text)))
	}
	if strings.Contains(text, "Second section") {
		t.Fatal("section boundary not preferred")
	}
	lines := strings.Repeat("line of brewing text\n", 300)
	text, capped = CapEntityText(lines)
	if !capped {
		t.Fatal("expected capped fallback")
	}
	if len([]rune(text)) > MaxEntityChars {
		t.Fatalf("fallback too long: %d", len([]rune(text)))
	}
	trimmed := strings.TrimSuffix(text, TruncationNote)
	trimmed = strings.TrimRight(trimmed, " \t\r\n")
	if !strings.HasSuffix(trimmed, "line of brewing text") {
		t.Fatalf("fallback did not cut at newline: %q", trimmed[len(trimmed)-40:])
	}
}

func TestMissingDirWarningAndTypePrecedence(t *testing.T) {
	docs, warnings := LoadDocuments([]string{fixtureDir(t), filepath.Join(t.TempDir(), "does-not-exist")})
	if len(warnings) == 0 || !strings.Contains(warnings[0], "skipping") {
		t.Fatalf("expected missing-dir warning, got %v", warnings)
	}
	if len(docs) != 33 {
		t.Fatalf("docs = %d, want 33", len(docs))
	}
	if got := InferType("x/tables/thing.csv", "hop"); got != "hop" {
		t.Fatalf("explicit type precedence failed: %s", got)
	}
	if got := InferType("x/tables/thing.csv", ""); got != "table" {
		t.Fatalf("tables dir precedence failed: %s", got)
	}
	if got := InferType("x/ingredients/hop-cascade.md", ""); got != "hop" {
		t.Fatalf("prefix type failed: %s", got)
	}
}

func TestRenderRecipeAmountsAndNotes(t *testing.T) {
	xmlDoc := `<RECIPES><RECIPE>
		<NAME>Punk IPA</NAME><OG>0.0</OG><FG>0.0</FG><IBU>70</IBU>
		<STYLE><NAME>Generic Ale Profile</NAME><CATEGORY_NUMBER>0</CATEGORY_NUMBER></STYLE>
		<FERMENTABLES>
			<FERMENTABLE><NAME>Extra Pale</NAME><AMOUNT>4.38</AMOUNT></FERMENTABLE>
			<FERMENTABLE><NAME>Caramalt</NAME><AMOUNT>0.25</AMOUNT></FERMENTABLE>
			<FERMENTABLE><NAME>Crystal 150</NAME><AMOUNT>1</AMOUNT></FERMENTABLE>
		</FERMENTABLES>
		<HOPS>
			<HOP><NAME>Chinook</NAME><AMOUNT>0.02</AMOUNT><USE>Boil</USE><TIME>60</TIME><ALPHA>13.0</ALPHA></HOP>
			<HOP><NAME>Chinook</NAME><AMOUNT>0.005</AMOUNT><USE>Dry Hop</USE><TIME>0</TIME></HOP>
		</HOPS>
	</RECIPE></RECIPES>`
	var root xmlNode
	if err := xml.Unmarshal([]byte(xmlDoc), &root); err != nil {
		t.Fatal(err)
	}
	text, _, _ := RenderRecipe(root.descendants("RECIPE")[0])
	for _, want := range []string{
		"Style: Generic Ale Profile\n",
		"- Extra Pale, 4.38 kg",
		"- Caramalt, 250 g",
		"- Crystal 150, 1 kg",
		"- Chinook, 20 g, boil 60 min, alpha 13%",
		"- Chinook, 5 g, dry hop",
		"IBU 70",
	} {
		if !strings.Contains(text, want) {
			t.Fatalf("missing %q in:\n%s", want, text)
		}
	}
	if strings.Contains(text, "OG 0.0") || strings.Contains(text, "FG 0.0") {
		t.Fatalf("zero placeholders kept:\n%s", text)
	}
	notes := cleanNotes("Brewdog Noise Test\n\nTagline: Test Ale.\nDescription:\n" +
		strings.Repeat("hoppy ", 200) + "\n\nFood pairing:\n[cheese]\n\nContributed by: Someone\nPunkAPI id: 29")
	if strings.Contains(notes, "Contributed by") || strings.Contains(notes, "PunkAPI id") || strings.Contains(notes, "Brewdog Noise Test") {
		t.Fatalf("noise not stripped: %q", notes)
	}
	if !strings.HasPrefix(notes, "Tagline: Test Ale.") || !strings.HasSuffix(notes, NotesTruncation) {
		t.Fatalf("notes cleaning wrong: %q", notes)
	}
	if len([]rune(notes)) > NotesMaxChars+len([]rune(NotesTruncation)) {
		t.Fatalf("notes too long: %d", len([]rune(notes)))
	}
}
