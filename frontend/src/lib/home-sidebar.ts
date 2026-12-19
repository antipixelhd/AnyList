import {createHash} from 'node:crypto';

export type HomeSidebar = {
  viewer_id: number;
  username: string;
  show_screen: boolean;
  show_playing: boolean;
  show_achievements: boolean;
  playing_label: string;
};

export type HomePanels = {
  progress: {entries: any[]; watching_count: number} | null;
  upcoming: {results: any[]} | null;
  playing: {results: any[]; total: number} | null;
};

const revision = (input: unknown) => createHash('sha256').update(JSON.stringify(input)).digest('base64url');

export function homePanelRevisions(viewer: HomeSidebar, {progress, upcoming, playing}: HomePanels) {
  // Fingerprint the same input used to render markup and seed the editor, including empty and failed reads.
  return {
    screen: revision([viewer.viewer_id, viewer.show_screen, viewer.show_screen && progress?.entries]),
    upcoming: revision([viewer.viewer_id, viewer.show_screen, viewer.show_screen && upcoming]),
    games: revision([viewer.viewer_id, viewer.show_playing, viewer.show_playing &&
      [viewer.username, viewer.show_achievements, viewer.playing_label, playing]]),
    count: viewer.show_screen ? String(progress?.watching_count ?? '') : '0',
  };
}
