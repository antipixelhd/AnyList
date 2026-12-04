import {timestamp} from './date-time';

/** Shared cards retain their typed keys; games never collide with Media ids. */
export function mergeActivityFeeds(feeds:any[][],limit=60){
  const unique=new Map<string,any>();
  for(const row of feeds.flat()){
    const previous=unique.get(row.key);
    if(!previous||(timestamp(row.created_at)?.getTime()||0)>(timestamp(previous.created_at)?.getTime()||0))unique.set(row.key,row);
  }
  return [...unique.values()].sort((a,b)=>(timestamp(b.created_at)?.getTime()||0)-(timestamp(a.created_at)?.getTime()||0)||String(b.key).localeCompare(String(a.key))).slice(0,limit);
}
