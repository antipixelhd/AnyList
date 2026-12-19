import { api } from "./api";

/** Whether the signed-in user has a Stremio, Nuvio or Jellyfin connection for library sync. */
export function hasStreamingLibraryConnection(locals: App.Locals): Promise<boolean> {
  const available = locals.pageContext?.has_streaming_library;
  if (typeof available === 'boolean') return Promise.resolve(available);
  const {token} = locals;
  if (!token) return Promise.resolve(false);
  return locals.streamingLibraryAvailability ??= api.auth.getConnections(token)
    .then(connections => connections.some(connection => connection.type === "stremio" || connection.type === "nuvio" || connection.type === "jellyfin"))
    .catch(() => false);
}
