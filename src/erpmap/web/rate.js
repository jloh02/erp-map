// Run this file as a Chrome DevTools snippet on a Google My Maps editor page.
globalThis.erpMyMaps = (() => {
  const nameKey = "str:bmFtZQ==";
  const rateKey = "str:Y3VycmVudF9yYXRl";
  const descriptionKey = "str:ZGVzY3JpcHRpb24=";
  const FIELD_KEYS = {
    current_rate: rateKey,
    description: descriptionKey,
  };

  function editorUrl() {
    const url = new URL(location.href);
    const mapId = url.searchParams.get("mid");
    if (url.origin !== "https://www.google.com" ||
        !/^\/maps\/d\/(?:u\/\d+\/)?edit$/.test(url.pathname) ||
        !mapId || !/^[\w-]+$/.test(mapId)) {
      throw new Error("Open the Google My Maps editor for the map you want to edit.");
    }
    url.search = new URLSearchParams({ mid: mapId });
    url.hash = "";
    return url;
  }

  function attributeValue(attributes, key) {
    return attributes.find((attribute) => attribute?.[9] === key)?.[4] ?? null;
  }

  async function readMap(url) {
    const response = await fetch(url, {
      cache: "no-store",
      credentials: "same-origin",
      redirect: "error",
      signal: AbortSignal.timeout(15_000),
    });
    if (!response.ok) throw new Error(`My Maps editor returned HTTP ${response.status}.`);

    const html = await response.text();
    let pageData;
    for (const [, script] of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script\s*>/gi)) {
      const assignment = script.match(/\b_pageData\s*=\s*(\{[\s\S]*\})\s*;?\s*$/);
      if (!assignment) continue;
      pageData = JSON.parse(assignment[1]);
      break;
    }
    if (!pageData) throw new Error("The editor did not return My Maps data. Check that you can edit the map.");

    const { mapdataJson, xsrfToken } = pageData;
    const [metadata, layers] = JSON.parse(mapdataJson);
    const mapId = url.searchParams.get("mid");
    if (metadata?.[0] !== mapId || !Array.isArray(layers) || typeof xsrfToken !== "string" || !xsrfToken) {
      throw new Error("The editor returned an unexpected map or data format.");
    }

    // §3.2 (notes/research/mymaps-programmatic-write-spike-2026-12-13.md): request[2] = data[0][5][6], default 1.
    const protocolVersion = metadata?.[5]?.[6] ?? 1;
    if (typeof protocolVersion !== "number" || !Number.isInteger(protocolVersion)) {
      throw new Error("The editor returned an unexpected map or data format.");
    }

    return {
      mapId,
      xsrfToken,
      protocolVersion,
      layers: layers.map((layer) => ({
        id: layer[0],
        name: layer[1],
        markers: (layer[17] ?? []).map((marker) => ({
          id: marker[0],
          name: attributeValue(marker[11] ?? [], nameKey),
          rate: attributeValue(marker[11] ?? [], rateKey),
          description: attributeValue(marker[11] ?? [], descriptionKey),
        })),
      })),
    };
  }

  function requireMarker(layers, layerId, markerId) {
    const marker = layers.find((layer) => layer.id === layerId)
      ?.markers.find((item) => item.id === markerId);
    if (!marker) throw new Error("The marker ID was not found in that layer.");
    return marker;
  }

  function findMarker(layers, layerId, markerId) {
    const marker = requireMarker(layers, layerId, markerId);
    if (typeof marker.rate !== "string") throw new Error("The marker has no text current_rate value.");
    return marker;
  }

  function fieldMutation(mapId, layerId, markerId, key, text, protocolVersion) {
    if (!Number.isInteger(protocolVersion)) {
      throw new Error("The mutate protocol version must be an integer read from the map.");
    }
    const attribute = Array(10).fill(null);
    attribute[4] = text;
    attribute[7] = 1;
    attribute[9] = key;

    const marker = Array(12).fill(null);
    marker[0] = markerId;
    marker[11] = [attribute];

    const request = Array(31).fill(null);
    request[0] = mapId;
    request[2] = protocolVersion;
    request[30] = [[mapId, null, null, null, [null, [marker], null, layerId]]];
    return request;
  }

  function rateMutation(mapId, layerId, markerId, rate, protocolVersion) {
    return fieldMutation(mapId, layerId, markerId, rateKey, rate, protocolVersion);
  }

  async function inspect() {
    const { mapId, layers } = await readMap(editorUrl());
    return { mapId, layers };
  }

  async function setRate({ layerId, markerId, from, to }) {
    for (const rate of [from, to]) {
      if (typeof rate !== "string" || !/^\$(?:0|[1-9]\d*)(?:\.\d{1,2})?$/.test(rate)) {
        throw new Error("Use dollar labels such as $0, $2 or $1.50 for both rates.");
      }
    }

    const url = editorUrl();
    const { mapId, xsrfToken, protocolVersion, layers } = await readMap(url);
    const marker = findMarker(layers, layerId, markerId);
    if (marker.rate === to) return { changed: false, marker };
    if (marker.rate !== from) throw new Error(`Expected ${from} but the marker has ${marker.rate}.`);

    const mutationUrl = new URL("mutate?cid=mp&rt=j", url);
    const response = await fetch(mutationUrl, {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
      signal: AbortSignal.timeout(15_000),
      body: new URLSearchParams({
        "f.req": JSON.stringify(rateMutation(mapId, layerId, markerId, to, protocolVersion)),
        at: xsrfToken,
      }),
    });
    if (!response.ok) throw new Error(`My Maps write returned HTTP ${response.status}.`);

    const saved = findMarker((await readMap(url)).layers, layerId, markerId);
    if (saved.rate !== to) {
      throw new Error(`My Maps returned ${saved.rate} after the write. Check the editor before retrying.`);
    }
    return { changed: true, marker: saved };
  }

  async function setField({ layerId, markerId, field, text }) {
    const key = FIELD_KEYS[field];
    if (!key) throw new Error(`Unsupported field: ${field}.`);
    if (typeof text !== "string" || text.length > 4000) {
      throw new Error("Text must be a string of at most 4000 characters.");
    }

    const url = editorUrl();
    const { mapId, xsrfToken, protocolVersion, layers } = await readMap(url);
    const marker = requireMarker(layers, layerId, markerId);
    if (marker[field] === text) return { changed: false, marker };

    const mutationUrl = new URL("mutate?cid=mp&rt=j", url);
    const response = await fetch(mutationUrl, {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
      signal: AbortSignal.timeout(15_000),
      body: new URLSearchParams({
        "f.req": JSON.stringify(fieldMutation(mapId, layerId, markerId, key, text, protocolVersion)),
        at: xsrfToken,
      }),
    });
    if (!response.ok) throw new Error(`My Maps write returned HTTP ${response.status}.`);

    const saved = requireMarker((await readMap(url)).layers, layerId, markerId);
    if (saved[field] !== text) {
      throw new Error(`My Maps returned a different ${field} after the write. Check the editor before retrying.`);
    }
    return { changed: true, marker: saved };
  }

  return Object.freeze({ inspect, setRate, setField });
})();
