// The open layers (sheets and popovers), newest on top. Esc closes the top one (`closeTop`,
// which `core/keys.js` asks first). A layer is `{ close() }`; `open` returns a handle whose
// `release()` takes the layer off the stack when it closed by itself (a choice, a click
// outside), without closing anything else.

export function createLayers() {
  const stack = [];
  return {
    open(layer) {
      stack.push(layer);
      return {
        layer,
        release() {
          const at = stack.indexOf(layer);
          if (at >= 0) stack.splice(at, 1);
        },
      };
    },
    closeTop() {
      const layer = stack.pop();
      if (!layer) return false;
      layer.close();
      return true;
    },
    top: () => stack[stack.length - 1] ?? null,
    size: () => stack.length,
  };
}
