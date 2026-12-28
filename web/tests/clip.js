// In-memory PyAV fixture, 15 silent grey frames at 1 fps. Exercise the real media element.
export const clip = Buffer.from(
  "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQJChYECGFOAZwEAAAAAAANgEU2bdLpNu4tTq4QVSalmU6yBoU27i1OrhBZUrmtTrIHGTbuMU6uEElTDZ1OsggEYTbuMU6uEHFO7a1OsggMm7AEAAAAAAABZAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAVSalmoCrXsYMPQkBNgIRMYXZmV0GETGF2ZkSJiEDNTAAAAAAAFlSua82uAQAAAAAAAETXgQFzxYgAAAAAAAAAAZyBACK1nIN1bmSIgQCGhVZfVlA4g4EBI+ODhDuaygDghrCBILqBElXugQDsAQAAAAAAAAIAABJUw2e1c3OyY8CLY8WIAAAAAAAAAAFnyKFFo4hEVVJBVElPTkSHkzAwOjAwOjE1LjAwMDAwMDAwMAAfQ7Z1QLvngQCjo4EAAIAwAgCdASogABIAAEcIhYWImYSIAgIAB5DzycD++sGAo5mBA+gA0QEABRCsABgAHlf0DAAPmAD+6MQAo5qBB9AA0QEABRCsABgAKlf0DAAEsAD+6DNFgKOagQu4ANEBAAUQrAAYACpX9AwABLAA/ueFjACjmYEPoADRAQAFEKwAGAAeV/QMAA+YAP7ndQCjo4ETiIAwAgCdASogABIAAEcIhYWImYSIAgIAB5DzycD++TOgH0O2dUCx54IXcKOZgQAAANEBAAUQrAAYAB5X9AwAD5gA/uXdAKOZgQPoANEBAAUQrAAYAB5X9AwAD5gA/uTqAKOagQfQANEBAAUQrAAYACpX9AwABLAA/uP3nACjmYELuADRAQAFEKwAGAAeV/QMAA+YAP7j3gCjo4EPoIAwAgCdASogABIAAEcIhYWImYSIAgIAB5DzycD+9rkAo5mBE4gA0QEABRCsABgAHlf0DAAPmAD+4aQAH0O2ddfngi7go5mBAAAA0QEABRCsABgAHlf0DAAPmAD+4JQAo5qBA+gA0QEABRCsABgAKlf0DAAEsAD+33UcAKOagQfQANEBAAUQrAAYACpX9AwABLAA/t4D2gAcU7trtbuPs4EAt4r3gQHxggFS8IEDu5CzghOIt4r3gQHxggFS8IGWu5CzgicQt4r3gQHxggIT8IFx",
  "base64",
);

// Chromium only seeks beyond zero when the fixture supports byte ranges.
export function serveClip(route) {
  const range = route.request().headers().range;
  const from = Number(range?.match(/bytes=(\d+)/)?.[1] || 0);
  return route.fulfill({
    status: range ? 206 : 200,
    contentType: "video/webm",
    headers: {
      "Accept-Ranges": "bytes",
      ...(range
        ? {
            "Content-Range":
              "bytes " + from + "-" + (clip.length - 1) + "/" + clip.length,
          }
        : {}),
    },
    body: clip.subarray(from),
  });
}
