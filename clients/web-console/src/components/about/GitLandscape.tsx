import {memo} from 'react'
// 暖纸上的湖畔。图形随控制台主题切换，只作背景。
function Lake(){
  let seed=4263
  const rnd=()=>((seed=seed*16807%2147483647)-1)/2147483646
  const num=(n: number)=>Math.round(n*10)/10
  function ridge(points: [number,number][],rough=1){
    let line=''
    for(let j=0;j<points.length-1;j++){
      const [x,y]=points[j]!, [x2,y2]=points[j+1]!
      for(let u=x;u<x2;u+=1.5){
        const t=(u-x)/(x2-x)
        const a=(t*t*(3-2*t)*.45+t*.55)
        line+=num(u)+','+num(y+(y2-y)*a+(rnd()-.5)*rough+.54*Math.sin(.52*u))+' '
      }
    }
    return 'M'+line+'L'+points.at(-1)![0]+' 224H'+points[0]![0]+'Z'
  }
  function pine(x: number,y: number,h: number,w=.31){
    const shift=(rnd()-.5)*h*.07
    let path='M'+num(x+shift)+' '+num(y-h)
    for(let s=1;s<=10;s++){
      const a=s/12
      path+='L'+num(x+shift*(1-a)+h*w*(.1+a)*(.32+rnd()*.35))+' '+num(y-h+h*a)+'l-'+num(h*w*.21*a)+' -'+num(h*.023)
    }
    let left=''
    for(let s=10;s>=1;s--){
      const a=s/12
      left+='L'+num(x+shift*(1-a)-h*w*(.1+a)*(.36+rnd()*.36))+' '+num(y-h+h*(a+.03))+'l'+num(h*w*.2*a)+' -'+num(h*.024)
    }
    return path+'L'+num(x+h*.02)+' '+num(y-h*.2)+'v'+num(h*.22)+'h-'+num(h*.04)+'v-'+num(h*.2)+left+'Z'
  }
  function grove(x1: number,x2: number,n: number,size: number,fn: (x: number) => number){
    return Array.from({length:n},(_,i)=>{
      const x=x1+(x2-x1)*(i+rnd())/n
      return pine(x,fn(x),size*(.2+rnd()*.87),.23+rnd()*.28)
    }).join(' ')
  }
  const ripples=Array.from({length:100},(_,k)=>{
    const x=100+rnd()*506, y=155+rnd()*68
    return <path key={k} d={'M'+num(x)+' '+num(y)+'h'+num(2+rnd()*26)} stroke={k%3?'var(--wave)':'var(--mist)'} opacity={num(.18+rnd()*.5)} strokeWidth={num(.3+rnd()*.9)}/>
  })
  return <svg className="up-landscape" aria-hidden="true" focusable="false" viewBox="0 0 650 220" preserveAspectRatio="xMaxYMax slice">
    <defs>
      <linearGradient id="up-sky" x2="0" y2="1">
        <stop stopColor="var(--sky)"/><stop offset=".68" stopColor="var(--mist)"/>
      </linearGradient>
      <linearGradient id="up-water" x2="0" y2="1">
        <stop stopColor="var(--mist)"/><stop offset="1" stopColor="var(--lake)"/>
      </linearGradient>
      <linearGradient id="up-ridge" x2="0" y2="1">
        <stop stopColor="var(--range2)"/><stop offset=".94" stopColor="var(--mist)"/>
      </linearGradient>
      <filter id="up-grain" x="0%" y="0%" width="100%" height="100%">
        <feTurbulence type="fractalNoise" baseFrequency=".55" numOctaves="3" stitchTiles="stitch" seed="7"/>
        <feColorMatrix type="saturate" values="0"/>
      </filter>
    </defs>
    <path fill="url(#up-sky)" d="M0 0H650V220H0Z"/>
    <g fill="var(--sun)"><circle cx="409" cy="71" r="48" opacity=".07"/><circle cx="409" cy="71" r="33" opacity=".13"/><circle cx="409" cy="71" r="25"/></g>
    <g fill="none" stroke="var(--cloud)" strokeLinecap="round" opacity=".78">
      <path d="M118 54q54-8 94-2t100-1m57 26q17-3 38-2t62 0m85-39 41-1m-90 2 37-.7M315 68h28" strokeWidth="1.3"/>
      <path d="M156 46q22-7 50 1t49 0M374 79h74m20-41q29-3 53 1t38 0" strokeWidth="2.1"/>
    </g>
    <g fill="none" stroke="var(--fir)" strokeWidth="1.55" opacity=".92" strokeLinecap="round">
      <path d="M281 58q6-1 10 5 2-7 9-9m10 0q4-1 7 2 1-5 5-6m-57 21q4 0 6 3 2-5 6-5"/>
    </g>
    <path fill="var(--range1)" d={ridge([[0,85],[130,94],[173,77],[234,100],[271,87],[300,96],[314,94],[355,109],[423,86],[455,90],[505,58],[555,51],[615,77],[656,44]],2.6)}/>
    <path fill="url(#up-ridge)" d={ridge([[0,65],[140,63],[198,85],[233,90],[270,106],[327,110],[372,123],[423,113],[477,104],[513,89],[534,87],[578,70],[606,66],[657,42]],2.2)}/>
    <path fill="var(--range2)" opacity=".82" d={ridge([[0,100],[139,112],[188,100],[236,119],[279,124],[328,135],[380,137],[435,134],[489,124],[518,116],[545,111],[607,90],[652,81]],2.1)}/>
    <path fill="var(--range3)" d={ridge([[0,110],[125,93],[189,116],[230,120],[281,137],[338,144],[370,151],[443,155],[494,140],[552,127],[625,99],[655,95]],1.7)}/>
    <path fill="var(--range3)" d={grove(137,338,85,11,x=>103+(x-137)*.225+3*Math.sin(x*.08))}/>
    <path fill="var(--ridge)" opacity=".92" d={ridge([[0,123],[88,112],[213,136],[257,148],[315,154],[446,158],[477,148],[516,140],[563,126],[601,120],[654,98]],1.4)}/>
    <path fill="var(--ridge)" d={grove(471,656,105,18,x=>149-(x-471)*.22+2*Math.sin(x*.113))}/>
    <path fill="url(#up-water)" d="M0 152H650V220H0Z"/>
    <path fill="var(--wave)" d="M470 152h180v39l-96-9-42-13-79-6 79-4-58-2zm-185 0H0v30l194-7 93-16-38-3h54z" opacity=".36"/>
    <g>{ripples}</g>
    <g fill="var(--range3)"><path d="m107 139 161 19 29 4-15 1H63z"/><path d={grove(172,279,35,20,x=>148+(x-172)*.156)}/></g>
    <g fill="var(--fir)">
      <path d="M397 170q34-4 61-15t44-7l18 2 21 5q26 2 50-17t59-29v64l-102 1-42-3-72 2z"/>
      <path d={grove(434,480,17,28,x=>167-(x-434)*.28)}/>
      <path d={grove(528,650,41,48,x=>164-Math.max(0,x-556)*.48)}/>
      <path d={pine(565,163,68)+pine(591,156,73)+pine(546,158,44)}/>
    </g>
    <path d="M490 149v-15l13-12 12 13v16z" fill="var(--wall)"/>
    <path d="M513 134h20v17h-20z" fill="var(--wallShade)"/>
    <path d="m484 137 17-18 25 2 12 15-23 1-14-14-13 15zm12-1h7v13h-7zm20-17v-7h4v9" fill="var(--roof)"/>
    <path d="M505 137h5v6h-5zM519 137h5v6h-5zM526 137h4v6h-4z" fill="var(--window)"/>
    <path d="M518 108c1-9 13-8 16-16q1-4 9-7" stroke="var(--cloud)" fill="none" opacity=".85" strokeWidth="2"/>
    <path d="m418 172 102 1 72 20-81-10 3-3z" fill="var(--fir)" opacity=".24"/>
    <path d="M314 181l31-1-5 4h-21zM330 178v-24l-1-2v26z" fill="var(--roof)"/>
    <path d="M327 154v23h-12zM332 160l8 16h-8z" fill="var(--sail)"/>
    <path d="M311 186h43m-39 3h19m-11 3h11" fill="none" stroke="var(--wave)" strokeWidth="1.4"/>
    <g fill="var(--near)">
      <path d="M387 220c54-7 107-17 158-39s71-23 105-32v71z"/>
      <path d={grove(530,653,36,44,x=>192-(x-530)*.29+Math.sin(x/20)*4)}/>
      <path d={pine(617,194,104,.36)+pine(642,176,112,.39)+pine(594,186,80,.38)+pine(567,196,48)}/>
    </g>
    <path d="M0 0H650V220H0Z" filter="url(#up-grain)" opacity=".135" style={{mixBlendMode:'multiply'}}/>
  </svg>
}
export const Landscape=memo(Lake)
