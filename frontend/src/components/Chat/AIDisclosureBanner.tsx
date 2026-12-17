// Persistent AI interaction disclosure (EU AI Act Art. 50(1)).
// Intentionally not dismissable: it stays visible for the whole session in the chat panel.
export function AIDisclosureBanner(): JSX.Element {
  return (
    <div
      role="note"
      aria-labelledby="ai-disclosure-title"
      className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900"
    >
      <p id="ai-disclosure-title" className="font-semibold">
        You are interacting with an AI system
      </p>
      <p className="mt-1 text-amber-800">
        Answers in this chat are generated automatically by a large language model from your project data. They
        can be incomplete or wrong. Check the cited sources and have a qualified professional review any answer
        before relying on it for inspection, safety or compliance decisions. Fixed system messages (errors, no data
        found) are labelled as not AI-generated. Use "Provenance" on an answer to download its model information and
        sources.
      </p>
    </div>
  )
}
