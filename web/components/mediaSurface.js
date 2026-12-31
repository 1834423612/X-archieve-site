// Cancel the browser's media actions from the first contact, including when
// playback is paused or the hold timer has not fired yet. Keep native scrolling,
// pinch zoom, text inputs, and the viewer's explicit download action intact.
const suppressed = new WeakSet();

export const mediaSurface = {
  onPointerDownCapture(event) {
    suppressed.delete(event.currentTarget);
  },
  onContextMenuCapture(event) {
    if (event.target.closest("input,textarea,[contenteditable=true]")) return;
    const link = event.target.closest("a");
    if (link && link !== event.currentTarget && !event.target.closest("img,video")) return;
    event.preventDefault();
    suppressed.add(event.currentTarget);
  },
  onDragStartCapture(event) {
    if (event.target.closest("img,video")) event.preventDefault();
  },
  onClickCapture(event) {
    // Some WebViews synthesize a click after a cancelled long-press menu.
    if (suppressed.delete(event.currentTarget) && event.detail) {
      event.preventDefault();
      event.stopPropagation();
    }
  },
};
