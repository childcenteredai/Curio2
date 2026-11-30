/**
 * Nova's explanation bullets (backend/knowledge/explanations.json) mark keywords
 * as **...**, copied from the bold text of the KG doc's "Full Explanations" tab.
 * In the bubble every sentence starts on its own line and keywords are highlighted;
 * Nova speaks and types the plain text.
 */

export interface KeywordRun {
  text: string
  keyword: boolean
  /** Offset of the run in the plain text */
  start: number
}

export interface Sentence {
  runs: KeywordRun[]
  start: number
  end: number
}

export interface ExplanationText {
  /** Without markers: what Nova says and the typewriter counts */
  plain: string
  sentences: Sentence[]
}

/** A sentence ends at . ! or ? (maybe closing a quote) before a space and a capital */
const SENTENCE_END = /[.!?]["”’)]?(?=\s+["“(]?[A-Z0-9])/g

export function parseExplanation(marked: string): ExplanationText {
  // Plain text, and where each keyword starts and stops in it
  let plain = ''
  const keywordAt: boolean[] = []
  let keyword = false
  for (let i = 0; i < marked.length; i++) {
    if (marked[i] === '*' && marked[i + 1] === '*') {
      keyword = !keyword
      i++
      continue
    }
    plain += marked[i]
    keywordAt.push(keyword)
  }

  const bounds: Array<[number, number]> = []
  let from = 0
  for (const match of plain.matchAll(SENTENCE_END)) {
    const end = match.index + match[0].length
    bounds.push([from, end])
    from = end
    while (from < plain.length && /\s/.test(plain[from]!)) from++
  }
  if (from < plain.length) bounds.push([from, plain.length])

  const sentences = bounds.map(([start, end]) => {
    const runs: KeywordRun[] = []
    for (let i = start; i < end; i++) {
      const last = runs[runs.length - 1]
      if (last && last.keyword === keywordAt[i]) last.text += plain[i]
      else runs.push({ text: plain[i]!, keyword: keywordAt[i]!, start: i })
    }
    return { runs, start, end }
  })
  return { plain, sentences }
}

/** Plain text of a marked bullet */
export const plainExplanation = (marked: string) => parseExplanation(marked).plain
