import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {dirname,join} from 'node:path';
import {fileURLToPath} from 'node:url';
import test from 'node:test';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const overviewStyles = readFileSync(join(root, 'src/styles/profile-overview.css'), 'utf8');
const favoritesStyles = readFileSync(join(root, 'src/styles/favorites-page.css'), 'utf8');
const favoritesPage = readFileSync(join(root, 'src/pages/user/[username]/favorites.astro'), 'utf8');
const favoriteCard = readFileSync(join(root, 'src/components/FavoriteCard.astro'), 'utf8');
const favoritesPanel = readFileSync(join(root, 'src/lib/profile-favorites-panel.ts'), 'utf8');

test('profile overview keeps its compact favorite poster tracks', () => {
  assert.match(
    overviewStyles,
    /\.favorite-posters\s*\{[^}]*grid-template-columns:\s*repeat\(auto-fill,\s*minmax\(64px,\s*84px\)\)/s,
  );
});

test('Favorites page cards expand the final row on desktop and mobile', () => {
  assert.match(
    favoritesStyles,
    /\.favorites-page \.favorites-grid\s*\{[^}]*grid-template-columns:repeat\(auto-fit,minmax\(108px,1fr\)\)/s,
  );
  assert.match(
    favoritesStyles,
    /@media \(max-width:650px\)[\s\S]*grid-template-columns:repeat\(auto-fit,minmax\(84px,1fr\)/,
  );
});

test('game favorites keep their own grid section and use the shared favorite card markup', () => {
  assert.match(favoritesPage, /data-favorites-group=\{group\.type\}/);
  assert.match(favoritesPage, /group\.type==='game'\?'game-favorites'/);
  assert.match(favoritesPage, /<div class="favorite-posters favorites-grid">/);
  assert.match(favoritesPage, /<FavoriteCard item=\{item\} owner=\{profile\.owner\}\/>/);
});

test('expanded favorite cards request an image candidate that matches their grid size', () => {
  assert.match(favoriteCard, /sizes:'\(max-width:650px\) 30vw, min\(30vw, 342px\)'/);
  assert.match(favoritesPanel, /sizes:'\(max-width:650px\) 30vw, min\(30vw, 342px\)'/);
});
