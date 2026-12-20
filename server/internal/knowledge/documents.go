// Package knowledge ports ingestion (loading, chunking), the SQLite vector
// store and exact cosine search from the Python application.
package knowledge

import (
	"encoding/csv"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	ChunkSize       = 2000
	ChunkOverlap    = 200
	MaxEntityChars  = 2600
	NotesMaxChars   = 400
	NotesTruncation = " [...]"
	TruncationNote  = "\n\n(truncated: document continues beyond this chunk)\n"
)

var noSplitTypes = map[string]bool{"recipe": true, "table": true, "bjcp_style": true}

var typeDirs = []struct{ dir, typ string }{
	{"recipes", "recipe"},
	{"bjcp", "bjcp_style"},
	{"styles", "style"},
}

var prefixTypes = map[string]bool{"hop": true, "malt": true, "yeast": true}

var nameColumns = []string{"name", "ingredient", "item", "style", "hop", "malt", "yeast"}

var notesNoisePrefixes = []string{"contributed by:", "punkapi id:"}

// Chunk is one indexed entity/chunk with the Python ingest metadata fields.
type Chunk struct {
	Source  string
	Type    string
	Title   string
	Content string
	Extra   map[string]any
}

// Metadata returns the full metadata map (source/type/title + extras), using
// the same keys as ingest.py.
func (c Chunk) Metadata() map[string]any {
	meta := map[string]any{
		"source": c.Source,
		"type":   c.Type,
		"title":  c.Title,
	}
	for k, v := range c.Extra {
		meta[k] = v
	}
	return meta
}

// InferType mirrors ingest.infer_type.
func InferType(relPath, explicit string) string {
	if e := strings.TrimSpace(explicit); e != "" {
		return strings.ToLower(e)
	}
	slash := filepath.ToSlash(relPath)
	parts := strings.Split(slash, "/")
	partSet := map[string]bool{}
	for _, p := range parts {
		partSet[strings.ToLower(p)] = true
	}
	for _, td := range typeDirs {
		if partSet[td.dir] {
			return td.typ
		}
	}
	base := parts[len(parts)-1]
	stem := strings.TrimSuffix(base, filepath.Ext(base))
	prefix := strings.ToLower(strings.SplitN(stem, "-", 2)[0])
	if prefixTypes[prefix] {
		return prefix
	}
	if partSet["tables"] {
		return "table"
	}
	return "ingredient"
}

// extractTitle returns the first markdown H1 heading, or fallback.
func extractTitle(text, fallback string) string {
	for _, line := range strings.Split(text, "\n") {
		line = strings.TrimSuffix(line, "\r")
		if strings.HasPrefix(line, "# ") {
			return strings.TrimSpace(line[2:])
		}
	}
	return fallback
}

func normalizeNewlines(text string) string {
	text = strings.ReplaceAll(text, "\r\n", "\n")
	return strings.ReplaceAll(text, "\r", "\n")
}

func textDoc(path, dataDir string) (Chunk, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Chunk{}, err
	}
	text := normalizeNewlines(string(data))
	rel, err := filepath.Rel(dataDir, path)
	if err != nil {
		return Chunk{}, err
	}
	rel = filepath.ToSlash(rel)
	stem := strings.TrimSuffix(filepath.Base(path), filepath.Ext(path))
	return Chunk{
		Source:  rel,
		Type:    InferType(rel, ""),
		Title:   extractTitle(text, stem),
		Content: text,
	}, nil
}

// ---- BeerXML -------------------------------------------------------------

type xmlNode struct {
	XMLName  xml.Name
	Text     string    `xml:",chardata"`
	Children []xmlNode `xml:",any"`
}

func (n *xmlNode) child(tag string) *xmlNode {
	for i := range n.Children {
		if n.Children[i].XMLName.Local == tag {
			return &n.Children[i]
		}
	}
	return nil
}

func (n *xmlNode) descendants(tag string) []*xmlNode {
	var out []*xmlNode
	var walk func(*xmlNode)
	walk = func(cur *xmlNode) {
		for i := range cur.Children {
			ch := &cur.Children[i]
			if ch.XMLName.Local == tag {
				out = append(out, ch)
			}
			walk(ch)
		}
	}
	walk(n)
	return out
}

func elText(parent *xmlNode, tag string) string {
	if parent == nil {
		return ""
	}
	el := parent.child(tag)
	if el == nil {
		return ""
	}
	return strings.TrimSpace(el.Text)
}

func parseFloat(text string) (float64, bool) {
	text = strings.TrimSpace(text)
	if text == "" {
		return 0, false
	}
	v, err := strconv.ParseFloat(text, 64)
	if err != nil {
		return 0, false
	}
	return v, true
}

func numOrNil(text string) (float64, bool) {
	return parseFloat(text)
}

func positive(text string) (float64, bool) {
	v, ok := numOrNil(text)
	if !ok || v <= 0 {
		return 0, false
	}
	return v, true
}

func fmtNum(v float64) string {
	text := strconv.FormatFloat(v, 'f', 3, 64)
	text = strings.TrimRight(text, "0")
	text = strings.TrimRight(text, ".")
	if text == "" || text == "-0" {
		return "0"
	}
	return text
}

func fmtAmount(kg float64) string {
	if kg < 1 {
		return fmtNum(kg*1000) + " g"
	}
	return fmtNum(kg) + " kg"
}

func cleanNotes(notes string) string {
	notes = strings.ReplaceAll(notes, "\r\n", "\n")
	notes = strings.ReplaceAll(notes, "\r", "\n")
	var lines []string
	for _, line := range strings.Split(notes, "\n") {
		s := strings.TrimSpace(line)
		lower := strings.ToLower(s)
		skip := false
		for _, p := range notesNoisePrefixes {
			if strings.HasPrefix(lower, p) {
				skip = true
				break
			}
		}
		if !skip {
			lines = append(lines, s)
		}
	}
	joined := strings.Join(lines, "\n")
	var paragraphs []string
	for _, p := range strings.Split(joined, "\n\n") {
		if strings.TrimSpace(p) == "" {
			continue
		}
		paragraphs = append(paragraphs, strings.Join(strings.Fields(p), " "))
	}
	for len(paragraphs) > 1 && utf8.RuneCountInString(paragraphs[0]) < 80 &&
		!strings.HasSuffix(strings.TrimRight(paragraphs[0], " "), ".") &&
		!strings.HasSuffix(strings.TrimRight(paragraphs[0], " "), "!") &&
		!strings.HasSuffix(strings.TrimRight(paragraphs[0], " "), "?") {
		paragraphs = paragraphs[1:]
	}
	if len(paragraphs) == 0 {
		return ""
	}
	text := paragraphs[0]
	runes := []rune(text)
	if len(runes) > NotesMaxChars {
		cut := string(runes[:NotesMaxChars])
		if idx := strings.LastIndex(cut, " "); idx >= 0 {
			cut = cut[:idx]
		}
		text = strings.TrimRight(cut, " \t\r\n") + NotesTruncation
	}
	return text
}

// RenderRecipe mirrors ingest.render_recipe.
func RenderRecipe(recipe *xmlNode) (content, name, style string) {
	name = elText(recipe, "NAME")
	styleEl := recipe.child("STYLE")
	style = elText(styleEl, "NAME")
	number := elText(styleEl, "CATEGORY_NUMBER")
	letter := elText(styleEl, "STYLE_LETTER")

	lines := []string{fmt.Sprintf("# %s (recipe)", orDefault(name, "Unnamed recipe")), ""}
	if style != "" {
		suffix := ""
		if _, ok := positive(number); ok {
			suffix = fmt.Sprintf(" (%s%s)", number, letter)
		}
		lines = append(lines, "Style: "+style+suffix, "")
	}
	var facts []string
	for _, f := range []struct{ tag, unit string }{
		{"BATCH_SIZE", " L"},
		{"BOIL_SIZE", " L"},
		{"BOIL_TIME", " min"},
		{"EFFICIENCY", "%"},
	} {
		if v, ok := positive(elText(recipe, f.tag)); ok {
			facts = append(facts, strings.ToLower(strings.ReplaceAll(f.tag, "_", " "))+" "+fmtNum(v)+f.unit)
		}
	}
	for _, tag := range []string{"OG", "FG", "IBU"} {
		if v, ok := positive(elText(recipe, tag)); ok {
			facts = append(facts, tag+" "+fmtNum(v))
		}
	}
	if v, ok := positive(elText(recipe, "ABV")); ok {
		facts = append(facts, "ABV "+fmtNum(v)+"%")
	}
	if v, ok := positive(elText(recipe, "COLOR")); ok {
		facts = append(facts, "COLOR "+fmtNum(v)+" SRM")
	}
	if len(facts) > 0 {
		lines = append(lines, strings.Join(facts, ", "), "")
	}

	if fermentables := recipe.descendants("FERMENTABLE"); len(fermentables) > 0 {
		lines = append(lines, "## Fermentables")
		for _, f := range fermentables {
			fields := []string{orDefault(elText(f, "NAME"), "unnamed")}
			if amount, ok := positive(elText(f, "AMOUNT")); ok {
				fields = append(fields, fmtAmount(amount))
			}
			if color, ok := positive(elText(f, "COLOR")); ok {
				fields = append(fields, fmtNum(color)+" SRM")
			}
			lines = append(lines, "- "+strings.Join(fields, ", "))
		}
		lines = append(lines, "")
	}
	if hops := recipe.descendants("HOP"); len(hops) > 0 {
		lines = append(lines, "## Hops")
		for _, h := range hops {
			fields := []string{orDefault(elText(h, "NAME"), "unnamed")}
			if amount, ok := positive(elText(h, "AMOUNT")); ok {
				fields = append(fields, fmtAmount(amount))
			}
			use := elText(h, "USE")
			timeMin, timeOK := positive(elText(h, "TIME"))
			if use != "" && timeOK {
				fields = append(fields, strings.ToLower(use)+" "+fmtNum(timeMin)+" min")
			} else if use != "" {
				fields = append(fields, strings.ToLower(use))
			}
			if alpha, ok := positive(elText(h, "ALPHA")); ok {
				fields = append(fields, "alpha "+fmtNum(alpha)+"%")
			}
			lines = append(lines, "- "+strings.Join(fields, ", "))
		}
		lines = append(lines, "")
	}
	if yeasts := recipe.descendants("YEAST"); len(yeasts) > 0 {
		lines = append(lines, "## Yeast")
		for _, y := range yeasts {
			fields := []string{orDefault(elText(y, "NAME"), "unnamed")}
			if form := elText(y, "FORM"); form != "" {
				fields = append(fields, strings.ToLower(form))
			}
			if atten, ok := positive(elText(y, "ATTENUATION")); ok {
				fields = append(fields, "attenuation "+fmtNum(atten)+"%")
			}
			lines = append(lines, "- "+strings.Join(fields, ", "))
		}
		lines = append(lines, "")
	}
	if notes := cleanNotes(elText(recipe, "NOTES")); notes != "" {
		lines = append(lines, "## Notes", notes)
	}
	content = strings.TrimSpace(strings.Join(lines, "\n")) + "\n"
	return content, name, style
}

func orDefault(v, def string) string {
	if v == "" {
		return def
	}
	return v
}

func loadRecipeFile(path, dataDir string, warnings *[]string) []Chunk {
	rel, _ := filepath.Rel(dataDir, path)
	rel = filepath.ToSlash(rel)
	data, err := os.ReadFile(path)
	if err != nil {
		*warnings = append(*warnings, fmt.Sprintf("Warning: cannot parse %s as XML (%v); loading as text", filepath.Base(path), err))
		ch, _ := textDoc(path, dataDir)
		return []Chunk{ch}
	}
	text := string(data)
	text = strings.TrimPrefix(text, "\uFEFF")
	var root xmlNode
	dec := xml.NewDecoder(strings.NewReader(text))
	if err := dec.Decode(&root); err != nil {
		*warnings = append(*warnings, fmt.Sprintf("Warning: cannot parse %s as XML (%v); loading as text", filepath.Base(path), err))
		ch, _ := textDoc(path, dataDir)
		return []Chunk{ch}
	}
	recipes := root.descendants("RECIPE")
	if len(recipes) == 0 {
		*warnings = append(*warnings, fmt.Sprintf("Warning: no <RECIPE> elements in %s; loading as text", filepath.Base(path)))
		ch, _ := textDoc(path, dataDir)
		return []Chunk{ch}
	}
	stem := strings.TrimSuffix(filepath.Base(path), filepath.Ext(path))
	out := make([]Chunk, 0, len(recipes))
	for _, r := range recipes {
		content, name, style := RenderRecipe(r)
		title := name
		if title == "" {
			title = stem
		}
		out = append(out, Chunk{
			Source:  rel,
			Type:    "recipe",
			Title:   title,
			Content: content,
			Extra:   map[string]any{"name": name, "style": style},
		})
	}
	return out
}

// ---- CSV tables ----------------------------------------------------------

type rowField struct {
	key   string
	value string
}

func loadTableRows(path, dataDir string, warnings *[]string) []Chunk {
	rel, _ := filepath.Rel(dataDir, path)
	rel = filepath.ToSlash(rel)
	base := filepath.Base(path)
	tableLabel := strings.ReplaceAll(strings.TrimSuffix(base, filepath.Ext(base)), "-", " ")
	f, err := os.Open(path)
	if err != nil {
		*warnings = append(*warnings, fmt.Sprintf("Warning: cannot read %s (%v); skipping", base, err))
		return nil
	}
	defer f.Close()
	// Strip UTF-8 BOM.
	br := f
	var first [3]byte
	if n, _ := io.ReadFull(f, first[:]); n == 3 && string(first[:]) == "\uFEFF" {
		br = f
	} else {
		_, _ = f.Seek(0, io.SeekStart)
		br = f
	}
	reader := csv.NewReader(br)
	reader.FieldsPerRecord = -1
	reader.LazyQuotes = true
	header, err := reader.Read()
	if err == io.EOF {
		*warnings = append(*warnings, fmt.Sprintf("Warning: no header row in %s; skipping", base))
		return nil
	}
	if err != nil {
		*warnings = append(*warnings, fmt.Sprintf("Warning: cannot read %s (%v); skipping", base, err))
		return nil
	}
	headerKeys := make([]string, len(header))
	for i, h := range header {
		headerKeys[i] = strings.TrimSpace(h)
	}
	var docs []Chunk
	rowNum := 0
	for {
		raw, err := reader.Read()
		if err == io.EOF {
			break
		}
		if err != nil {
			continue
		}
		rowNum++
		row := make([]rowField, 0, len(headerKeys))
		indexByKey := map[string]int{}
		for i, key := range headerKeys {
			if key == "" {
				continue
			}
			val := ""
			if i < len(raw) {
				val = strings.TrimSpace(raw[i])
			}
			if val == "" {
				continue
			}
			if idx, ok := indexByKey[key]; ok {
				row[idx].value = val
			} else {
				indexByKey[key] = len(row)
				row = append(row, rowField{key: key, value: val})
			}
		}
		if len(row) == 0 {
			continue
		}
		explicit := ""
		for _, rf := range row {
			if strings.ToLower(rf.key) == "type" {
				explicit = rf.value
				break
			}
		}
		cells := make([]rowField, 0, len(row))
		for _, rf := range row {
			if strings.ToLower(rf.key) != "type" {
				cells = append(cells, rf)
			}
		}
		if len(cells) == 0 {
			continue
		}
		title := rowTitle(row)
		if title == "" {
			title = fmt.Sprintf("%s row %d", tableLabel, rowNum)
		}
		var b strings.Builder
		b.WriteString("# " + tableLabel + ": " + title + "\n")
		for i, c := range cells {
			if i > 0 {
				b.WriteString("\n")
			}
			b.WriteString("- " + c.key + ": " + c.value)
		}
		docs = append(docs, Chunk{
			Source:  rel,
			Type:    InferType(rel, explicit),
			Title:   title,
			Content: b.String(),
		})
	}
	// Match Python: when DictReader has no fieldnames (empty file), warn.
	_ = warnings
	return docs
}

func rowTitle(row []rowField) string {
	byKey := map[string]string{}
	for _, rf := range row {
		byKey[rf.key] = rf.value
	}
	for _, col := range nameColumns {
		if v := byKey[col]; v != "" {
			return v
		}
	}
	for _, rf := range row {
		if strings.ToLower(rf.key) != "type" && rf.value != "" {
			return rf.value
		}
	}
	return ""
}

// LoadDocuments mirrors ingest.load_documents: canonical files from every
// data dir, warnings for missing dirs and unparseable files.
func LoadDocuments(dataDirs []string) ([]Chunk, []string) {
	var docs []Chunk
	var warnings []string
	for _, dataDir := range dataDirs {
		info, err := os.Stat(dataDir)
		if err != nil || !info.IsDir() {
			warnings = append(warnings, fmt.Sprintf("Warning: data dir not found, skipping: %s", dataDir))
			continue
		}
		for _, ext := range []string{".md", ".txt", ".xml", ".csv"} {
			var files []string
			_ = filepath.WalkDir(dataDir, func(path string, d os.DirEntry, err error) error {
				if err != nil || d.IsDir() {
					return nil
				}
				if strings.ToLower(filepath.Ext(path)) == ext {
					files = append(files, path)
				}
				return nil
			})
			sort.Slice(files, func(i, j int) bool {
				ri, _ := filepath.Rel(dataDir, files[i])
				rj, _ := filepath.Rel(dataDir, files[j])
				return filepath.ToSlash(ri) < filepath.ToSlash(rj)
			})
			for _, path := range files {
				switch ext {
				case ".csv":
					docs = append(docs, loadTableRows(path, dataDir, &warnings)...)
				case ".xml":
					docs = append(docs, loadRecipeFile(path, dataDir, &warnings)...)
				default:
					ch, err := textDoc(path, dataDir)
					if err != nil {
						warnings = append(warnings, fmt.Sprintf("Warning: cannot read %s (%v); skipping", path, err))
						continue
					}
					docs = append(docs, ch)
				}
			}
		}
	}
	return docs, warnings
}

// ---- Chunking ------------------------------------------------------------

// CapEntityText bounds a never-split entity, preferring a section boundary
// in the second half of the budget. Returns the capped text and whether it
// was capped.
func CapEntityText(text string) (string, bool) {
	runes := []rune(text)
	if len(runes) <= MaxEntityChars {
		return text, false
	}
	noteLen := utf8.RuneCountInString(TruncationNote)
	budget := MaxEntityChars - noteLen
	cutRunes := runes[:budget]
	cut := string(cutRunes)
	idx := strings.LastIndex(cut, "\n## ")
	if idx >= 0 {
		// index is in bytes; compare in rune terms equivalent enough for ASCII
		// headings, but compute rune index to match Python exactly.
		runeCut := []rune(cut)
		runeIdx := 0
		for i := range runeCut {
			if strings.HasPrefix(string(runeCut[i:]), "\n## ") {
				runeIdx = i
			}
		}
		if runeIdx >= budget/2 {
			cut = string(runeCut[:runeIdx])
			return strings.TrimRight(cut, " \t\r\n\v\f") + TruncationNote, true
		}
	}
	if nl := strings.LastIndex(cut, "\n"); nl > 0 {
		// Python rfind is on characters; newlines are single-byte in UTF-8 so
		// byte index gives the same cut point in the string.
		cut = cut[:nl]
	}
	return strings.TrimRight(cut, " \t\r\n\v\f") + TruncationNote, true
}

// ChunkDocuments mirrors ingest.chunk_documents. Returns chunks and the count
// of split non-nosplit docs.
func ChunkDocuments(docs []Chunk) ([]Chunk, int) {
	var chunks []Chunk
	nSplit := 0
	for _, doc := range docs {
		if noSplitTypes[doc.Type] {
			text, capped := CapEntityText(doc.Content)
			if capped {
				extra := map[string]any{}
				for k, v := range doc.Extra {
					extra[k] = v
				}
				extra["truncated"] = true
				extra["chars"] = utf8.RuneCountInString(doc.Content)
				doc.Content = text
				doc.Extra = extra
			}
			chunks = append(chunks, doc)
			continue
		}
		parts := splitRecursive(doc.Content, []string{"\n\n", "\n", " ", ""}, ChunkSize, ChunkOverlap)
		if len(parts) > 1 {
			nSplit++
		}
		for _, part := range parts {
			cp := doc
			cp.Content = part
			chunks = append(chunks, cp)
		}
	}
	return chunks, nSplit
}

// splitRecursive approximates LangChain's RecursiveCharacterTextSplitter
// with keep_separator=True: split on the first separator present, recurse on
// pieces that are still too long, and merge small pieces with overlap.
func splitRecursive(text string, separators []string, chunkSize, overlap int) []string {
	if utf8.RuneCountInString(text) <= chunkSize {
		trimmed := strings.TrimSpace(text)
		if trimmed == "" {
			return nil
		}
		return []string{trimmed}
	}
	if len(separators) == 0 {
		return hardSplit(text, chunkSize, overlap)
	}
	sep := separators[0]
	rest := separators[1:]
	if sep == "" {
		return hardSplit(text, chunkSize, overlap)
	}
	if !strings.Contains(text, sep) {
		return splitRecursive(text, rest, chunkSize, overlap)
	}
	// Keep separator attached to the preceding piece.
	raw := strings.Split(text, sep)
	pieces := make([]string, 0, len(raw))
	for i, p := range raw {
		if i < len(raw)-1 {
			pieces = append(pieces, p+sep)
		} else if p != "" {
			pieces = append(pieces, p)
		}
	}
	var good []string
	var out []string
	for _, piece := range pieces {
		if utf8.RuneCountInString(piece) < chunkSize {
			good = append(good, piece)
			continue
		}
		if len(good) > 0 {
			out = append(out, mergeSplits(good, chunkSize, overlap)...)
			good = nil
		}
		if len(rest) == 0 {
			out = append(out, piece)
		} else {
			out = append(out, splitRecursive(piece, rest, chunkSize, overlap)...)
		}
	}
	if len(good) > 0 {
		out = append(out, mergeSplits(good, chunkSize, overlap)...)
	}
	return out
}

func mergeSplits(splits []string, chunkSize, overlap int) []string {
	var out []string
	var current []string
	total := 0
	for _, s := range splits {
		l := utf8.RuneCountInString(s)
		if total+l > chunkSize && len(current) > 0 {
			doc := strings.TrimSpace(strings.Join(current, ""))
			if doc != "" {
				out = append(out, doc)
			}
			for total > overlap && len(current) > 0 {
				total -= utf8.RuneCountInString(current[0])
				current = current[1:]
			}
			if len(current) == 0 {
				total = 0
			}
		}
		current = append(current, s)
		total += l
	}
	if len(current) > 0 {
		doc := strings.TrimSpace(strings.Join(current, ""))
		if doc != "" {
			out = append(out, doc)
		}
	}
	if len(out) == 0 && len(splits) > 0 {
		doc := strings.TrimSpace(strings.Join(splits, ""))
		if doc != "" {
			return []string{doc}
		}
	}
	return out
}

func hardSplit(text string, chunkSize, overlap int) []string {
	runes := []rune(text)
	if len(runes) <= chunkSize {
		return []string{text}
	}
	step := chunkSize - overlap
	if step <= 0 {
		step = chunkSize
	}
	var out []string
	for start := 0; start < len(runes); start += step {
		end := start + chunkSize
		if end > len(runes) {
			end = len(runes)
		}
		piece := strings.TrimSpace(string(runes[start:end]))
		if piece != "" {
			out = append(out, piece)
		}
		if end == len(runes) {
			break
		}
	}
	return out
}

// MarshalMetadata serializes chunk metadata for storage/API.
func MarshalMetadata(meta map[string]any) string {
	b, err := json.Marshal(meta)
	if err != nil {
		return "{}"
	}
	return string(b)
}
