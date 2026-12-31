// Build untrusted game sources from a closed virtual file set. Never execute project code.
import {build} from "esbuild";
import path from "node:path";
import {fileURLToPath} from "node:url";

const root=fileURLToPath(new URL(".",import.meta.url));
let input="";
process.stdin.setEncoding("utf8");
for await(const chunk of process.stdin) input+=chunk;
const {files,engine}=JSON.parse(input);
const denied=()=>({errors:[{text:"Only relative source modules and the approved engine can be imported"}]});
const sources={
  name:"game-sources",
  setup(builder){
    builder.onResolve({filter:/.*/},args=>{
      if(args.kind==="entry-point")return {path:"src/main.ts",namespace:"game"};
      if(args.namespace!=="game") return;
      if(args.path==="three" && engine==="three") return {path:path.join(root,"node_modules/three/build/three.module.js")};
      if(!args.path.startsWith("./")&&!args.path.startsWith("../"))return denied();
      if(args.kind==="url-token")return denied();
      const base=path.posix.join(path.posix.dirname(args.importer),args.path);
      const candidates=[base,base+".ts",base+".js",base+".tsx",base+"/index.ts",base.replace(/\.js$/,".ts")];
      const found=candidates.find(k=>k.startsWith("src/") && Object.hasOwn(files,k));
      if(!found)return {errors:[{text:"Unknown local source "+args.path.slice(0,128)}]};
      return {path:found,namespace:"game"};
    });
    builder.onLoad({filter:/.*/, namespace:"game"},({path:filename})=>{
      const ext=path.posix.extname(filename).slice(1);
      const loader=["ts","tsx","js","json","css"].includes(ext)?ext:"text";
      return {contents:files[filename],loader};
    });
  }
};
function diagnostic({text,location}){
  return {text:text.slice(0,480),source:location?.file?.replace(/^game:/,"")||"",line:location?.line,column:location?.column};
}
try{
 const result=await build({entryPoints:["src/main.ts"],absWorkingDir:root, write:false, outfile:"game.js",bundle:true,
  platform:"browser",format:"iife",target:"es2020",charset:"utf8",minify:true,sourcemap:false,legalComments:"none",
  logLevel:"silent",plugins:[sources],metafile:true,logOverride:{"unsupported-dynamic-import":"error","unsupported-require-call":"error"}});
 const output=Object.fromEntries(result.outputFiles.map(file=>[path.basename(file.path),file.text]));
 const usesThree=Object.keys(result.metafile.inputs).some(name=>name.replaceAll("\\","/").includes("three/build/three.module.js"));
 if(engine==="three"&&!usesThree)throw Error("The plan requires an actual Three.js scene. Import from 'three'.");
 process.stdout.write(JSON.stringify({ok:true,files:output,warnings:result.warnings.slice(0,8).map(diagnostic)}));
}catch(error){
 const errors=error.errors?.slice(0,10).map(diagnostic)??[{text:error.message.slice(0,280)}];
 process.stdout.write(JSON.stringify({ok:false,errors}));
}
