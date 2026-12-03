// Downscale a photo in the browser before upload (Stack Tracker). Phone
// photos are 2-8MB; a coin photo reads fine at 2000px and a few hundred KB.
// Returns the original File untouched when it is already small, is not an
// image, cannot be decoded (e.g. a HEIC the browser cannot read), or when
// re-encoding would not make it smaller. Never throws.
const MAX_DIM = 2000;
const QUALITY = 0.85;
const SKIP_UNDER_BYTES = 600 * 1024;

async function decode(file) {
  if (typeof createImageBitmap === "function") {
    try {
      // from-image applies the EXIF rotation phones record, so a portrait
      // shot is not saved sideways.
      return await createImageBitmap(file, { imageOrientation: "from-image" });
    } catch {
      /* fall through to <img> */
    }
  }
  return await new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
    img.onerror = (e) => { URL.revokeObjectURL(url); reject(e); };
    img.src = url;
  });
}

export async function resizeImage(file, maxDim = MAX_DIM, quality = QUALITY) {
  try {
    if (!file || !file.type || !file.type.startsWith("image/")) return file;
    const bmp = await decode(file);
    const w = bmp.width, h = bmp.height;
    const scale = Math.min(1, maxDim / Math.max(w, h));
    if (scale === 1 && file.size <= SKIP_UNDER_BYTES) return file;
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(w * scale);
    canvas.height = Math.round(h * scale);
    canvas.getContext("2d").drawImage(bmp, 0, 0, canvas.width, canvas.height);
    if (bmp.close) bmp.close();
    const blob = await new Promise((res) => canvas.toBlob(res, "image/jpeg", quality));
    if (!blob || blob.size >= file.size) return file;
    const base = (file.name || "photo").replace(/\.[^.]+$/, "");
    return new File([blob], base + ".jpg", { type: "image/jpeg", lastModified: Date.now() });
  } catch {
    return file;
  }
}
