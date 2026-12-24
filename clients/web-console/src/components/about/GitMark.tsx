const lines = {
  branch:'M6 3v12m3 3c5 0 9-3 9-9M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0M21 6a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  up:'M12 16V3m-5 5 5-5 5 5M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3',
  undo:'m8 4-5 5 5 5M3 9h11a5.5 5.5 0 1 1 0 11h-4',
  time:'M12 7v5l3.5 2.5M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0',
  commit:'M2 12h6m8 0h6m-6 0a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
  more:'m6 9 6 6 6-6',
  arrow:'M4 12h16m-6-6 6 6-6 6',
  warn:'M10.4 4a1.85 1.85 0 0 1 3.2 0l8.1 14a1.85 1.85 0 0 1-1.6 2.8H3.9A1.85 1.85 0 0 1 2.3 18ZM12 9v5m0 3v.1',
};
export function Mark({name,size=16}: {name: keyof typeof lines; size?: number}){
  return <svg viewBox="0 0 24 24" fill="none" width={size} height={size} stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={lines[name]}/></svg>
}
