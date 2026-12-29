
var rule = {
    title: '如意影视',
    host: 'http://cj.rycjapi.com',
    homeUrl: 'http://cj.rycjapi.com/api.php/provide/vod/?ac=videolist&t=47&pg=1&pagesize=10',
    url: 'http://cj.rycjapi.com/api.php/provide/vod/?ac=videolist&t=fyclass&pg=fypage&pagesize=10',
    searchUrl: 'http://cj.rycjapi.com/api.php/provide/vod/?ac=videolist&wd=**&pg=fypage&pagesize=10',
    detailUrl: 'http://cj.rycjapi.com/api.php/provide/vod/?ac=detail&ids=fyid',
    class_name: '少儿&国产动漫&日韩动漫&欧美动漫&国产剧&韩国剧&欧美剧&大陆综艺&动作电影&喜剧电影&科幻电影&剧情电影&短剧&纪录片',
    class_url: '47&29&30&31&13&15&16&25&6&7&9&11&46&20',
    play_parse: true,
    lazy: 'js:var u=input.replace(/^https:\\/\\//,"http://");input={parse:0,url:u};',
    headers: {'User-Agent':'Mozilla/5.0'},
    timeout: 15000,
    推荐: 'js:var r=JSON.parse(request(input));var d=[];(r.list||[]).forEach(function(it){d.push({title:it.vod_name,img:(it.vod_pic||"").replace(/^https:\\/\\//,"http://"),desc:it.vod_remarks||"",url:String(it.vod_id)})});setResult(d);',
    一级: 'js:var r=JSON.parse(request(input));var d=[];(r.list||[]).forEach(function(it){d.push({title:it.vod_name,img:(it.vod_pic||"").replace(/^https:\\/\\//,"http://"),desc:it.vod_remarks||"",url:String(it.vod_id)})});setResult(d);',
    搜索: 'js:var r=JSON.parse(request(input));var d=[];(r.list||[]).forEach(function(it){d.push({title:it.vod_name,img:(it.vod_pic||"").replace(/^https:\\/\\//,"http://"),desc:it.vod_remarks||"",url:String(it.vod_id)})});setResult(d);',
    二级: 'js:var r=JSON.parse(request(input));var it=(r.list||[])[0]||{};var _pf=(it.vod_play_from||"在线播放").split("$$$");var _pu=(it.vod_play_url||"").split("$$$");var _i=0;for(var _k=0;_k<_pf.length;_k++){if(!/360zy|zy360|maowushi/i.test(_pf[_k]+(_pu[_k]||""))){_i=_k;break;}}var pu=(_pu[_i]||"").replace(/https:\\/\\//g,"http://");var pf=_pf[_i]||"在线播放";VOD={vod_id:String(it.vod_id||""),vod_name:it.vod_name||"",vod_pic:(it.vod_pic||"").replace(/^https:\\/\\//,"http://"),vod_remarks:it.vod_remarks||"",vod_actor:it.vod_actor||"",vod_director:it.vod_director||"",vod_content:(it.vod_content||"").replace(/<[^>]+>/g,""),vod_play_from:pf,vod_play_url:pu};'
};
