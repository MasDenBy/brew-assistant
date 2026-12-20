import type { Source } from "./types";
import { Markdown } from "./Markdown";

function sourceLabel(source: Source): string {
  return source.type + (source.guideline ? `, ${source.guideline} guideline` : "");
}

export function SourcesPanel({ sources, scope }: { sources: Source[]; scope?: string[] }) {
  if (!sources || sources.length === 0) return null;
  return (
    <details className="sources">
      <summary>Sources ({sources.length})</summary>
      <div className="sources-body">
        {scope && scope.length > 0 && <p className="sources-caption">searched: {scope.join(", ")}</p>}
        <p className="sources-caption">Retrieved sources — numbers match the [N] citations above</p>
        {sources.map((source, index) => (
          <details className="source-item" key={`${source.source}-${index}`}>
            <summary>
              {index + 1}. ({sourceLabel(source)}) {source.title} — {source.source}
            </summary>
            <div className="source-content">
              <Markdown text={source.content} />
            </div>
          </details>
        ))}
      </div>
    </details>
  );
}
