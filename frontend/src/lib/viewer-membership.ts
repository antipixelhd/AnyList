import type {BrowseItem} from './browse-card-actions';

type ScreenKind = 'movie' | 'series';
type ScreenScope = ScreenKind | 'all';
type MembershipRow = [id: number, kind: ScreenKind, status: string, score: number | null];
export type ScreenMembershipPayload = {scope: ScreenScope; revision: string; rows: MembershipRow[]};

type Snapshot = {revision: string; members: ReadonlyMap<number, MembershipRow>};

export class ViewerMembership {
  private owner: string | undefined;
  private scopes = new Map<ScreenScope, Snapshot>();
  private combined: Snapshot | undefined;

  clear() {
    this.scopes.clear();
    this.combined = undefined;
  }

  publish(owner: string | undefined, payload: ScreenMembershipPayload) {
    this.setOwner(owner);
    if (!owner || payload.revision.split(':', 1)[0] !== owner) return;
    if (this.scopes.get(payload.scope)?.revision === payload.revision) return;
    for (const [scope, snapshot] of this.scopes) {
      if (snapshot.revision !== payload.revision) this.scopes.delete(scope);
    }
    const snapshot = {revision: payload.revision, members: new Map(payload.rows.map(row => [row[0], row]))};
    this.scopes.set(payload.scope, snapshot);
    const movie = this.scopes.get('movie'), series = this.scopes.get('series');
    this.combined = this.scopes.get('all') ??
      (movie && series
        ? {revision: movie.revision, members: new Map([...movie.members, ...series.members])}
        : undefined);
  }

  private setOwner(owner: string | undefined) {
    if (owner !== this.owner) {
      this.clear();
      this.owner = owner;
    }
  }

  screen(owner: string | undefined, scope: ScreenScope = 'all') {
    this.setOwner(owner);
    return this.combined ?? this.scopes.get(scope);
  }
}

export function applyScreenMembership(items: BrowseItem[], snapshot: Snapshot) {
  for (const item of items) {
    const member = item.id ? snapshot.members.get(item.id) : undefined;
    item.list_status = member?.[1] === item.type ? member[2] : null;
    item.score = member?.[1] === item.type ? member[3] : null;
    item.editorDeferred = !!item.id;
  }
}

export const viewerMembership = new ViewerMembership();
if (typeof document !== 'undefined') {
  document.addEventListener('anylist:cache-invalidated', () => viewerMembership.clear());
  document.addEventListener('anylist:editor-state', event => {
    const type = (event as CustomEvent<{type: string}>).detail?.type;
    if (type === 'movie' || type === 'series') viewerMembership.clear();
  });
}
