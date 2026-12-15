const fs = require('fs'),assert = require('node:assert/strict'),vm = require('vm');
const html = fs.readFileSync('ECE-752-Benchmark-Explorer.html','utf8');
const code=html.split('<script>')[1].split('</script>')[0];
const ids=Object.fromEntries([...html.matchAll(/id="(.*?)"/g)].map(x=>[x[1],{value:'',innerHTML:'',insertAdjacentHTML(_,s){this.innerHTML+=s},append(b){this.children.push(b)},children:[],querySelector(){return {focus(){}}}}]));
const ctx={document:{getElementById:k=>ids[k],createElement:()=>({style:{},setAttribute(k,v){this[k]=v}}),querySelectorAll:()=>[]}};
Object.entries({input:'gather',policy:'both',variant:'aligned',mark:'200000',clean:'clean'}).forEach(([k,x])=>ids[k].value=x);
vm.createContext(ctx);vm.runInContext(code,ctx);
const command=s=>vm.runInContext(s,ctx);
assert.equal(command('aligned.length'),600);assert.equal(command('whole.length'),600);assert.equal(command('regions.length'),256);
const ok=()=>{for(const k of ['cell','pairs','allgrid','gaps','gridcount','neutral'])assert(!/NaN|undefined|Infinity/.test(ids[k].innerHTML),k)};
for(const input of command('inputs'))for(const variant of ['whole','aligned'])for(const target of [25000,50000,100000,200000])for(const policy of ['cap','both','fill']){
 Object.entries({input,policy,variant,mark:String(target)}).forEach(([k,x])=>ids[k].value=x);ids.heat.children=[];ctx.draw();assert.equal(ids.heat.children.length,25);ids.heat.children[7].onclick();ok();
}
for(const first of ['bursts','pollute'])for(const seed of [71,89,107,131,151,179,197,227])for(const clean of ['clean',''])for(const clock of ['dvfs','fixed'])for(const return_order of ['fresh','repeat']){
 Object.entries({first,seed:String(seed),clock,return_order,clean}).forEach(([k,x])=>ids[k].value=x);ctx.recall();ok();
}
console.log('Explorer passed 144 grid views and 128 region filters');