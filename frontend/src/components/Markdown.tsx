import { Fragment, type ReactNode } from "react";

// Tiny, safe renderer for the subset Genie uses: **bold**, bullet lines, line breaks. No HTML injection.
function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*)/g).map((part, i) =>
    part.startsWith("**") && part.endsWith("**") ? <strong key={i}>{part.slice(2, -2)}</strong> : <Fragment key={i}>{part}</Fragment>,
  );
}

export default function Markdown({ text }: { text: string }) {
  const lines = text.split("\n");
  return (
    <>
      {lines.map((line, i) => {
        const bullet = /^\s*[•\-*]\s+/.test(line);
        const content = bullet ? line.replace(/^\s*[•\-*]\s+/, "") : line;
        return bullet ? (
          <div key={i} className="md-bullet">
            <span>•</span>
            <span>{inline(content)}</span>
          </div>
        ) : (
          <div key={i} className={line.trim() ? "md-line" : "md-gap"}>
            {inline(content)}
          </div>
        );
      })}
    </>
  );
}

export const stripMarkdown = (t: string) => t.replace(/\*\*/g, "").replace(/[•]/g, "").replace(/₹/g, " rupees ");
