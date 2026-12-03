import { mountPeople } from './stats-people';
import type { createStatisticsArtwork } from './stats-artwork';
export const mountActors = (root: HTMLElement, settleScroll: (card: HTMLElement) => void, setArtwork: ReturnType<typeof createStatisticsArtwork>) => mountPeople(root, 'actors', settleScroll, setArtwork);
export const mountStaff = (root: HTMLElement, settleScroll: (card: HTMLElement) => void, setArtwork: ReturnType<typeof createStatisticsArtwork>) => mountPeople(root, 'staff', settleScroll, setArtwork);
