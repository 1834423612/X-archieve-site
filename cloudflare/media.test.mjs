import {test} from "node:test";
import assert from "node:assert/strict";
import {createHmac} from "node:crypto";
import worker from "./media.mjs";
const ORIGIN="https://media.example.org", SIGNING_SECRET="fixture";
const path="/objects/ab/"+"ab".repeat(32)+"/"+"9".repeat(32);
const meta={size:10,httpEtag:'"etag"',httpMetadata:{contentType:"video/mp4"}};
const env={ORIGIN,SIGNING_SECRET,ARCHIVE:{head:async()=>meta,get:async(key,opts)=>({...meta,body:opts.range?"345":"0123456789"})}};
const link=(seconds=60)=>{
 const exp=Math.floor(Date.now()/1000)+seconds;
 const url=ORIGIN+path;
 return url+"?expires="+exp+"&sig="+createHmac("sha256",SIGNING_SECRET).update(url+"\n"+exp).digest("hex")
};
const run=(url,init)=>worker.fetch(new Request(url,init),env);
test("denies expired, tampered and unsigned requests and all mutations",async()=>{
 for(const url of [ORIGIN+path,link(9999),link(-1),link().replace("/ab/","/aa/"),link()+"&expires=1",link().replace("media.","other.")])
  assert.equal((await run(url)).status,403);
 for(const method of ["POST","DELETE","PUT"])assert.equal((await run(link(),{method})).status,405);
});
test("valid GET HEAD and bounded byte ranges",async()=>{
 const response=await run(link());
 assert.equal(response.status,200);
 assert.equal(await response.text(),"0123456789");
 assert.equal((await run(link(),{method:"HEAD"})).body,null);
 const partial=await run(link(),{headers:{Range:"bytes=3-5"}});
 assert.equal(partial.status,206);assert.equal(partial.headers.get("Content-Range"),"bytes 3-5/10");
 assert.equal(await partial.text(),"345");
 for (const value of ["bytes=10-","bytes=-0","bytes=0-1,3-4"])
  assert.equal((await run(link(),{headers:{Range:value}})).status,416);
});
