/* A non-evaluating TypeBox reader for the authorized release bundles. */
const fs=require('fs'),ts=require(process.env.LING_TYPESCRIPT_MODULE || require.resolve('typescript',{paths:[require('path').resolve(__dirname,'../../clients/web-console')]}))
const file=process.argv[2],s=fs.readFileSync(file,'utf8'), ast=ts.createSourceFile(file,s,ts.ScriptTarget.Latest,true,ts.ScriptKind.JS);
const vars=new Map,classes=new Map;
for(const st of ast.statements){
 if(ts.isVariableStatement(st))for(const d of st.declarationList.declarations){if(ts.isIdentifier(d.name)&&d.initializer){vars.set(d.name.text,d.initializer);if(ts.isClassExpression(d.initializer))classes.set(d.name.text,d.initializer)}}
 if(ts.isClassDeclaration(st)&&st.name)classes.set(st.name.text,st)
}
const getName=(n)=>n.getText(ast).replace(/^['"]|['"]$/g,'');
function val(n,seen=new Set,bindings=new Map){
 if(!n||seen.has(n))throw Error('cycle');
 const next=new Set(seen).add(n),rec=(x)=>val(x,next,bindings);
 if(ts.isVoidExpression(n))return undefined;
 if(ts.isCallExpression(n)&&ts.isParenthesizedExpression(n.expression)&&ts.isArrowFunction(n.expression.expression)){
  const src=n.expression.expression.body.getText(ast);const members=[...src.matchAll(/\b[\w$]+\.([A-Z_]+) = "([a-z_]+)"/g)];if(members.length)return Object.fromEntries(members.map(m=>[m[1],m[2]]))
 }
 if(ts.isIdentifier(n)){if(bindings.has(n.text))return bindings.get(n.text);if(!vars.has(n.text))throw Error('unknown '+n.text);return rec(vars.get(n.text))}
 // Some TypeBox fields use a shared expression-bodied schema factory.
 // Only interpret its AST with literal arguments. Never execute bundle code.
 if(ts.isCallExpression(n)&&ts.isIdentifier(n.expression)){
  const fn=vars.get(n.expression.text);
  if(fn&&ts.isArrowFunction(fn)&&!ts.isBlock(fn.body)&&fn.parameters.length===n.arguments.length
     &&fn.parameters.every(p=>ts.isIdentifier(p.name)&&!p.initializer&&!p.dotDotDotToken)){
   const args=new Map(fn.parameters.map((p,i)=>[p.name.text,rec(n.arguments[i])]));
   return val(fn.body,next,args);
  }
 }
 if(ts.isParenthesizedExpression(n))return rec(n.expression)
 if(ts.isArrayLiteralExpression(n))return n.elements.flatMap(k=>ts.isSpreadElement(k)?rec(k.expression):[rec(k)]);
 if(ts.isObjectLiteralExpression(n)){let o={};for(const k of n.properties){if(ts.isPropertyAssignment(k))o[getName(k.name)]=rec(k.initializer);else if(ts.isSpreadAssignment(k))Object.assign(o,rec(k.expression));else if(ts.isShorthandPropertyAssignment(k))o[k.name.text]=rec(k.name);else throw Error('object kind '+k.getText(ast).slice(0,35))}return o}
 if(ts.isStringLiteralLike(n))return n.text;
 if(ts.isNumericLiteral(n))return +n.text;
 if(n.kind===ts.SyntaxKind.TrueKeyword||n.kind===ts.SyntaxKind.FalseKeyword)return n.kind===ts.SyntaxKind.TrueKeyword;
 if(ts.isPrefixUnaryExpression(n)){const x=rec(n.operand);if(n.operator===ts.SyntaxKind.ExclamationToken)return !x;if(n.operator===ts.SyntaxKind.MinusToken)return -x}
 if(ts.isBinaryExpression(n)&&n.operatorToken.kind===ts.SyntaxKind.AsteriskToken)return rec(n.left)*rec(n.right);
 if(ts.isPropertyAccessExpression(n)){const obj=rec(n.expression);if(obj[n.name.text]===undefined)throw Error('prop '+n.getText());return obj[n.name.text]}
 if(ts.isCallExpression(n)&&ts.isPropertyAccessExpression(n.expression)){
 const k=n.expression.name.text, arg=i=>rec(n.arguments[i]);
 if(['String','Number','Integer','Boolean','Null','Any','Unknown','Object','Array','Optional','Union','Literal','Record','Intersect','Composite','Omit','Pick','Partial','Unsafe','Ref','Uint8Array','Undefined','Void','Tuple','Enum'].includes(k)){
  switch(k){
   case 'String': case 'Number':case 'Boolean':case 'Integer':case 'Null': {let opts={};if(n.arguments.length) {try {opts=arg(0)||{}}catch{}}return {type:k.toLowerCase(),...(opts.default!==undefined?{default:opts.default}:{})}}
   case 'Void':return {type:'void'}; case 'Undefined': return {type:'null'};
   case 'Any':case 'Unknown':case 'Unsafe':return {};
   case 'Optional':return {...arg(0),'?':true};
   case 'Literal':return {const:arg(0)};
   case 'Union':return {anyOf:arg(0)};
   case 'Enum':return {enum:Object.values(arg(0))};
   case 'Ref': return {$ref:typeof(arg(0))==='string'?arg(0):'unresolved'};
   case 'Array':return {type:'array',items:arg(0)};
   case 'Tuple':return {type:'array',prefixItems:arg(0)};
   case 'Uint8Array':return {type:'array',items:{type:'integer'}};
   case 'Record':return {type:'object',additionalProperties:arg(1)};
   case 'Partial':return {...arg(0),required:[]};
   case 'Object':{
    const props=arg(0),opts=n.arguments[1];
    const extra=opts&&ts.isObjectLiteralExpression(opts)&&opts.properties.find(
     p=>ts.isPropertyAssignment(p)&&getName(p.name)==='additionalProperties'
    );
    const open=extra&&rec(extra.initializer);
    if(open&&!Object.keys(props).length)return {type:'object',additionalProperties:open};
    // Keep optionality on the field itself for later spreads of schema.properties.
    const required=Object.keys(props).filter(x=>!props[x]['?']);
    return {type:'object',properties:props,required,...(open?{additionalProperties:open}:{})};
   }
   case 'Composite':
   case 'Intersect':{const arr=arg(0);return {type:'object',properties:Object.assign({},...arr.map(x=>x.properties)),required:[...new Set(arr.flatMap(x=>x.required||[]))]}}
   case 'Omit':case 'Pick':{let parent=arg(0), set=new Set(arg(1)),keep=x=>k==='Pick'?set.has(x):!set.has(x);return {type:'object',properties:Object.fromEntries(Object.entries(parent.properties).filter(([x])=>keep(x))),required:parent.required.filter(keep)}}
  }
 }}
 throw Error('expression '+n.getText(ast).slice(0,105));
}
function field(cl,key,seen=new Set){if(!cl||seen.has(cl))return; seen.add(cl);let m=cl.members.find(x=>x.name&&getName(x.name)===key);if(m)return m.initializer;let h=cl.heritageClauses?.[0]?.types?.[0]?.expression?.getText(ast);return field(classes.get(h),key,seen)}
const idx=s.indexOf('_rate_limited`,'); const reg=s.slice(s.lastIndexOf('function ',idx),idx+400);
const name=reg.match(/const [\w$]+ = ([\w$]+)\(t, e\)/)?.[1];
if(!name)throw Error('Unsupported NapCat action registry');
const arr=s.slice(s.indexOf('function '+name+'('),s.lastIndexOf('function ',idx));const ids=[...arr.matchAll(/^\s*new ([\w$]+)\(/gm)].map(m=>m[1]);
const decor=reg.match(/\}\), ([\w$]+)\.forEach/)[1],esc=x=>x.replace(/[$]/g,'\\$');const dn=s.match(new RegExp('function ([\\w$]+)\\(t\\) \\{\\s*'+esc(decor)+'\\.push\\(t\\);'))[1];ids.push(...[...s.matchAll(new RegExp('\\[\\s*'+esc(dn)+'\\s*\\],\\s*([\\w$]+)\\);','g'))].map(m=>m[1]));
let data={};for(const id of ids){let c=classes.get(id); let n=val(field(c,'actionName'));let d={};for(let key of ['payloadSchema','returnSchema','actionSummary','actionDescription']){try{let f=field(c,key);if(f)d[key]=val(f)}catch(e){d[key+'_unresolved']=e.message}}const hm=c.members.find(x=>x.name&&getName(x.name)==='_handle');d.stub=!!hm?.body&&hm.body.statements.length===0;data[n]=d}
process.stdout.write(JSON.stringify(data,null,1));
