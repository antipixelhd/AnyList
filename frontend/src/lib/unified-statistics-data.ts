import {defaultGameCategories} from './list-categories.ts';
import type {Overview,OverviewResponse,MediaScope} from './stats-overview-data';
import {gameCard,gameChartRows,type GameStatsResponse,type GameStatsGroup,type GameStatsSort,type GameOverview} from './game-statistics-data.ts';

export type StatisticsDomain='screen'|'game';
export type UnifiedStatistics=OverviewResponse & {game?:GameStatsResponse;selectionSort?:string};
export const statisticsLabels={
  screen:{time:'Time Watched',count:'Titles',genresEmpty:'No watched genres.',companiesEmpty:'No watched studios.',chartEmpty:'No watched titles.'},
  game:{time:'Time Played',count:'Games',genresEmpty:'No played genres.',companiesEmpty:'No games yet.',chartEmpty:'No played games.'},
};
export const statisticsSections={screen:['overview','genres','actors','studios','staff'],game:['overview','genres','actors','developers','publishers','staff']};
export function statisticsSection(domain:StatisticsDomain,section:string){return statisticsSections[domain].includes(section)?section:'overview';}
export const statisticsSectionLabel=(section:string)=>section.charAt(0).toUpperCase()+section.slice(1);
export function statisticsPanel(section:string){return section==='developers'||section==='publishers'?'studios':section;}
export function emptyStatistics(media:MediaScope='all'):Overview{
  return {media_type:media,totals:{listed_titles:0,watched_titles:0,episode_plays:0,distinct_episodes:0,watch_minutes:0,watch_days:0,planned_minutes:0,planned_days:0,mean_score:null,standard_deviation:null,rated_titles:0},scores:[],episode_counts:[],statuses:[],formats:[],countries:[],release_years:[],watch_years:[],coverage:{}};
}
/** Presentation projection only: keep the complete Games contract alongside it. */
export function gameStatisticsView(game:GameStatsResponse,selectionSort='count'):UnifiedStatistics{
  const {rankings,...response}=game;
  const view=emptyStatistics();
  if(game.status==='ready'){
    if(game.section==='overview'){
      const data=game.data as GameOverview;
      view.totals={...view.totals,listed_titles:data.totals.listed_games,watched_titles:data.totals.completed_games,watch_minutes:(data.totals.recorded_seconds||0)/60,mean_score:data.totals.mean_score,standard_deviation:data.totals.standard_deviation,rated_titles:data.totals.rated_games};
      view.scores=gameChartRows(data.scores);view.episode_counts=gameChartRows(data.hours);view.release_years=gameChartRows(data.release_years);view.watch_years=gameChartRows(data.completion_years);
      view.statuses=(game.category_presentation||defaultGameCategories()).categories.filter(category=>!category.hidden).map(category=>({key:category.id,label:category.label,titles:data.statuses.find(row=>row.key===category.id)?.games||0}));view.coverage=data.coverage;
    }else{
      let groups=game.data as GameStatsGroup[];
      const order=rankings?.orders[selectionSort as GameStatsSort];
      if(order&&rankings){
        const byKey=new Map([...groups,...rankings.additional_groups].map(group=>[group.key,group]));
        groups=order.map(key=>byKey.get(key)!);
      }
      const rows=groups.slice(0,30).map(gameCard);
      if(game.section==='genres')view.genres=rows.map(row=>({...row,browse_filters:{movie:'',series:''}}));
      else if(game.section==='actors')view.actors=rows.map(row=>({...row,top_titles:row.top_titles.map(title=>({...title,character:null,character_image:null}))}));
      else if(game.section==='staff')view.staff=rows;
      else view.studios=rows;
    }
  }
  return {...response,selectionSort,status:game.status,overview:game.status==='ready'?view:null,game,next_update_at:new Date(Date.now()+(game.retry_after||3)*1000).toISOString()};
}

const SECTION_LIST_KEYS = ['genres', 'actors', 'studios', 'developers', 'publishers', 'staff'] as const;

/** Trim inactive section payloads from initial SSR JSON; inactive tabs load on demand via createStatisticsReader. */
export function projectInitialStatistics(data: UnifiedStatistics, activeSection: string): UnifiedStatistics {
  if (!data.overview) return data;
  const activePanel = statisticsPanel(activeSection);
  const overview: Overview = { ...data.overview };
  const mutable = overview as unknown as Record<string, unknown>;
  for (const key of SECTION_LIST_KEYS) {
    if (key !== activeSection && key !== activePanel && key in mutable) {
      delete mutable[key];
    }
  }
  return { ...data, overview };
}
