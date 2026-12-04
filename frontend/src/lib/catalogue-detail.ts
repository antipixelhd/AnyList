export async function catalogueDetail(id: number, kind: 'game' | 'book', token?: string,country?:string) {
  const params=new URLSearchParams();
  if(kind==='game') {
    params.set('compact_redirect','true');
    if(country)params.set('country',country);
  }
  const query=params.size?`?${params}`:'';
  const response = await fetch(`http://127.0.0.1:${process.env.BACKEND_PORT || '7331'}/catalogue/entities/${id}/details${query}`, {
    cache:'no-store',
    headers:token ? {Authorization:`Bearer ${token}`} : {},
  });
  if (!response.ok) throw new Error(response.status===404?'Not found.':'Unable to load this page. Please try again.');
  const detail = await response.json();
  if (detail.type !== kind) throw new Error('Not found.');
  return detail;
}
