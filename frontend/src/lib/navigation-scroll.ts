export type AstroNavigationType = 'push' | 'replace' | 'traverse' | 'form' | string;

/** Initial list alignment is only appropriate for a newly pushed destination. */
export function shouldAlignListLanding(navigationType: AstroNavigationType, destinationIsListLanding: boolean, hash = '') {
  return navigationType === 'push' && destinationIsListLanding && !hash;
}
