// Preserve atlas bookmarks from when the map was the homepage.
const atlasParams = new URLSearchParams(location.search);
if (["group", "ward", "layer", "plot", "year", "shootings", "cumulative", "review"].some(key => atlasParams.has(key))) {
  location.replace("atlas.html" + location.search + location.hash);
}
