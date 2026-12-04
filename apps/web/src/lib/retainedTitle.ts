import type { WorldStory } from './api/world'

// Older index records saved the link caption. Recover a title only from a complete retained cover heading.
const cardCover = /^(System Card:\s*Claude [a-z0-9][a-z0-9 .&()+/–-]{0,95}?)\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+(?:\d{1,2},?\s+)?\d{4}(?:\s+anthropic\.com)?$/i

export function retainedDocumentTitle(title: string, source?: string | null, excerpt?: string | null) {
  if (source !== 'anthropic-system-cards' || !/^read system card$/i.test(title.trim()) || !excerpt || excerpt.length > 320) return title
  const cover = excerpt.trim().replace(/\s+/g, ' ')
  return cardCover.exec(cover)?.[1] ?? title
}

export function retainedStoryTitle(story: Pick<WorldStory, 'headline' | 'source_id' | 'excerpt'>) {
  return retainedDocumentTitle(story.headline, story.source_id, story.excerpt)
}
