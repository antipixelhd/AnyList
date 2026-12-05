import {tracker} from './tracker';
import {mediaDomains,type MediaDomains} from './media-domains';

/** One private read shared by components in this SSR request, never across viewers. */
export function viewerMediaPreferences(locals:App.Locals):Promise<MediaDomains>{
  return locals.mediaPreferences??=(locals.token
    ?(locals.pageContext ? Promise.resolve(locals.pageContext.preferences) : tracker('preferences',locals.token))
      .then(mediaDomains).catch(()=>mediaDomains(null))
    :Promise.resolve(mediaDomains(null))).then(value=>{
      const approved=locals.user?.can_access_games===true;
      return {...value,can_access_games:approved,show_games:approved&&value.show_games,show_game_discovery:value.show_games};
    });
}
