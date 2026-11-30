import type { Rect } from '../constants/phenomena'

/** Absolute position for a Figma [x, y, w, h] rect inside a FigmaStage */
export const rectStyle = ([x, y, w, h]: Rect) => ({
  left: `${x}px`,
  top: `${y}px`,
  width: `${w}px`,
  height: `${h}px`
})

/** How long a room's illustration takes to zoom into place (--curio-glide in theme.css) */
export const GLIDE_MS = 1400

/**
 * Entering a garden room (Phenomenon.enter): how long the gentle zoom into its picture
 * takes, how it eases, and how long the picture rests there before moving aside
 */
export const ENTER_ZOOM_MS = 2200
export const ENTER_EASE = 'ease-in-out'
export const ENTER_HOLD_MS = 800

/** Runs `fn` once the current layout has been painted, so changing it afterwards animates */
export const afterPaint = (fn: () => void) => {
  requestAnimationFrame(() => requestAnimationFrame(fn))
}

/** Resolves once `src` is decoded (or after `maxMs`), so a zoom doesn't start on a blank picture */
export const imageReady = (src: string, maxMs = 1500): Promise<void> => {
  const img = new Image()
  img.src = src
  return Promise.race([
    img.decode().catch(() => undefined),
    new Promise<void>(resolve => setTimeout(resolve, maxMs))
  ])
}

const INTRO_PLAYED_KEY = 'curio_intro_played'

/** Scripted intros play once per browser session (not every time the child comes back) */
export function introPlayed(id: string): boolean {
  try {
    return JSON.parse(sessionStorage.getItem(INTRO_PLAYED_KEY) || '[]').includes(id)
  } catch {
    return false
  }
}

export function markIntroPlayed(id: string): void {
  try {
    const played: string[] = JSON.parse(sessionStorage.getItem(INTRO_PLAYED_KEY) || '[]')
    if (!played.includes(id)) played.push(id)
    sessionStorage.setItem(INTRO_PLAYED_KEY, JSON.stringify(played))
  } catch {
    // Storage blocked: the intro just plays again next time
  }
}
