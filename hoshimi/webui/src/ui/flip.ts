import { milliseconds, prefersReducedMotion } from '@/ui/motion/transitions';

/**
 * Elements gliding to the places a layout change gave them.
 *
 * FLIP: capture where each element is, let the change happen, then start each one back where it was
 * and release it to travel to where it now is. The capture is taken from the screen, so an element
 * still travelling from an earlier change is captured where it is *seen* and retargets from there
 * rather than snapping back.
 *
 * The travel is a Web Animation of the individual `translate` property, which adds to whatever the
 * element's own styles place it with. It never writes the element's `transition`: a row that is
 * placed by `transform` (a dragged one) keeps that placement and travels on top of it.
 *
 * A `TransitionGroup` does this for the lists it renders through its `*-move` class; this is for a
 * layout reordered by hand, where the dragged row must be excluded from the slide.
 */
export type LayoutCapture = Map<Element, DOMRect>;

/** Elements to capture, read before the layout changes. */
export function captureLayout(elements: Iterable<HTMLElement>): LayoutCapture {
  const capture: LayoutCapture = new Map();
  for (const element of elements) capture.set(element, element.getBoundingClientRect());
  return capture;
}

const travelling = new WeakMap<HTMLElement, Animation>();

/** Drop an element's travel at once, so it rests where the layout puts it. */
export function settle(element: HTMLElement): void {
  // An engine that hands back a placeholder animation (a test DOM) has nothing to cancel.
  travelling.get(element)?.cancel?.();
  travelling.delete(element);
}

export interface FlipOptions {
  /** An element whose place is not the layout's to decide: the one the pointer carries. */
  skip?: Element | null;
}

/**
 * Play every captured element from where it was to where the layout now puts it.
 *
 * Call once the change has rendered. An element without a capture has just arrived and has nowhere
 * to travel from; its own entrance shows it. Under reduced motion each element is simply where it
 * now belongs: the new order is the information, the travel only how it is delivered.
 */
export function playFlip(capture: LayoutCapture, elements: Iterable<HTMLElement>, options: FlipOptions = {}): void {
  const targets = [...elements].filter((element) => element !== options.skip);
  if (prefersReducedMotion()) {
    for (const element of targets) settle(element);
    return;
  }
  const root = getComputedStyle(document.documentElement);
  const duration = milliseconds(root.getPropertyValue('--md-sys-motion-duration-medium2')) || 300;
  const easing = root.getPropertyValue('--md-sys-motion-easing-emphasized').trim() || 'cubic-bezier(0.2, 0, 0, 1)';
  for (const element of targets) {
    const first = capture.get(element);
    if (!first) continue;
    // Measure the layout's place, not the travel still under way.
    settle(element);
    const last = element.getBoundingClientRect();
    const dx = first.left - last.left;
    const dy = first.top - last.top;
    if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) continue;
    if (typeof element.animate !== 'function' || duration <= 0) continue;
    let animation: Animation;
    try {
      // Every animation made in this task starts on the same frame, so they set off together.
      animation = element.animate([{ translate: `${dx}px ${dy}px` }, { translate: '0px 0px' }], {
        duration,
        easing,
        composite: 'add',
      });
    } catch {
      // An easing this engine cannot parse: the element is simply in place.
      continue;
    }
    // A travel cancelled by a later change rejects its `finished` promise; that is the normal way
    // an interrupted slide ends, not a failure.
    (animation as { finished?: Promise<unknown> }).finished?.catch?.(() => undefined);
    travelling.set(element, animation);
    animation.addEventListener('finish', () => {
      if (travelling.get(element) === animation) travelling.delete(element);
    });
  }
}

/** Marks an element `liftLeaving` took out of the flow. */
export const LIFTED_ATTRIBUTE = 'data-lifted';

/**
 * A leave hook that takes the leaving element out of the flow at the size and place it has, so the
 * elements around it close its room while it fades instead of waiting for it to vanish and then
 * jumping. Its positioned parent keeps it where it was.
 */
export function liftLeaving(element: Element): void {
  if (!(element instanceof HTMLElement)) return;
  const parent = (element.offsetParent as HTMLElement | null) ?? element.parentElement;
  if (!parent) return;
  const { offsetTop: top, offsetLeft: left, offsetWidth: width, offsetHeight: height } = element;
  const style = element.style;
  style.width = `${width}px`;
  style.height = `${height}px`;
  style.margin = '0';
  style.position = 'absolute';
  style.top = `${top}px`;
  style.left = `${left}px`;
  element.setAttribute(LIFTED_ATTRIBUTE, '');
}
