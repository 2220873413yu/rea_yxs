-- Primary Xiyou map only. Keep target identity in the client and use the game's own city actions.
if REA_PLAYER_ASSAULT then REA_PLAYER_ASSAULT.close() end
local api = {}
local core = assert(REA_AUTO_INFANTRY)
local models = CSLTypes.ModelManager.sharedInstance()
local main = models:getModel(CSLTypes.SLGMainModel)
local map = models:getModel(CSLTypes.SLGMapObjectModel)
local fog = models:getModel(CSLTypes.SLGWarFogModel)
local player = models:getModel(CSLTypes.MainModel)
local buildings = models:getModel(CSLTypes.SLGBuildingsModel)
local scene = CSLTypes.SceneNotifier.getInstance()
local available, availableAt, querying, selected
local attempting
local active, activeHeroes = {}, {}
local originalNotify = scene.notifyUpdateData
local rawNotify = rawget(scene, 'notifyUpdateData')
local originalArmyState = main.notifyStateChange
local rawArmyState = rawget(main, 'notifyStateChange')
local lastArmyList = {}
local closed = false
REA_PLAYER_ASSAULT_RETURN_SEQ=0

local function guard()
 assert(not closed and REA_HELPER_SESSION_VALID and REA_HELPER_SESSION_VALID(), 'Account session changed; reconnect the helper')
 assert(main:getSignedMapTypeID()==1, '当前只支持西游幻境的玩家讨伐')
end

-- A visible, cached empty cell and an unloaded or fogged cell carry different evidence.
local function cityAt(x,y)
 if type(x)~='number' or type(y)~='number' or x<0 or y<0 or not fog:isCellVisible(x,y,-1) then
  return nil,nil,nil,'unknown'
 end
 local city=map:getMainCity(x,y)
 if not city then
  local cache=map.mInViewDataChunkCacheManager
  local loaded=cache and cache:getChunkData(CSLTypes.SLGMapUtils.createKey(x,y))
  return nil,nil,nil,loaded and 'gone' or 'unknown'
 end
 local obj, brief=city and city[1], city and city[3]
 local uid=brief and brief[1]
 local pos=obj and obj[1]
 if not (type(uid)=='table' and type(uid[1])=='number' and type(uid[2])=='string' and
        type(uid[3])=='number' and type(uid[4])=='number' and (uid[1]~=0 or uid[2]~='') and pos and
        type(obj[2])=='number' and obj[2]>0 and obj[2]<=9007199254740991 and obj[2]%1==0) then
  return nil,nil,nil,'unknown'
 end
 return obj,brief,uid,'present'
end

-- The snapshot is a plain Lua table. Native TUserID equality requires native metadata on both operands.
local function targetState()
 guard()
 assert(selected,'请在地图选中主城，然后设置讨伐目标')
 local obj,brief,uid,status=cityAt(selected.x,selected.y)
 if status~='present' then return status end
 local saved=selected.uid
 if obj[2]~=selected.city or obj[1][1]~=selected.x or obj[1][2]~=selected.y or
    saved[1]~=uid[1] or saved[2]~=uid[2] or saved[3]~=uid[3] or saved[4]~=uid[4] then return 'gone' end
 return 'present',brief[5]
end

-- The client emits -9988 after storing a successful full army response, including the refresh it requests on return.
local function armyStateChanged(self,id,...)
 if not closed and self==main and id==-9988 and (attempting or next(active)) then
  local state=main._myActionState
  local list=state and state[1]==0 and state[2]
  if list then
   local seen,wake={},false
   for i=0,list:get_Count()-1 do
    local a=list:get_Item(i)
    if a[5]==6 then seen[a[1]]=true end
   end
   lastArmyList=seen
   for army,team in pairs(active) do
    if seen[army] then
     team.seen=true
     team.returnState=nil
    elseif team.seen then
     if not team.returnState then wake=true end
     team.returnState=state
    end
   end
   if wake then REA_PLAYER_ASSAULT_RETURN_SEQ=REA_PLAYER_ASSAULT_RETURN_SEQ+1 end
  end
 end
 if originalArmyState then return originalArmyState(self,id,...) end
end

-- Start both selection paths with the same ownership guard and discard any previously confirmed city.
local function preparePick()
 guard()
 assert(not attempting and not next(active),'仍有讨伐队伍待核对，请先在游戏确认已结束')
 selected,available,querying=nil,nil,false
end

-- Keep the full identity inside the client and show the player name and game display coordinates.
local function saveTarget(obj,brief,uid,shown)
 local pos=obj[1]
 selected={city=obj[2],x=pos[1],y=pos[2],uid={uid[1],uid[2],uid[3],uid[4]}}
 return core.encode_flat_state({name=CSLTypes.YXSUtils.GBK2UTF8(brief[2]),x=shown[1],y=shown[2],city_id=selected.city})
end

function api.pick()
 preparePick()
 local obj,brief,uid=cityAt(map:getCellX(),map:getCellY())
 assert(obj and not CSLTypes.CommonFunc.isSameUserID(player:getMyTUserID(),uid),'请选择视野里另一位玩家的主城')
 return saveTarget(obj,brief,uid,CSLTypes.SLGMapUtils.logicToDisplay(obj[1]))
end

-- Convert the coordinates printed by the map to the underlying cell, validating the conversion in both directions.
function api.pick_coordinate(x,y)
 preparePick()
 local cfg=map:GetMapInfo()
 local width,height=cfg and cfg[10],cfg and cfg[11]
 if type(width)~='number' or type(height)~='number' or width<=0 or height<=0 then
  return core.encode_flat_state({error='当前地图尺寸未读取，请等游戏地图加载后重试'})
 end
 if type(x)~='number' or type(y)~='number' or x%1~=0 or y%1~=0 or x<0 or x>=width or y<1 or y>height then
  return core.encode_flat_state({error='坐标超出当前地图范围'})
 end
 local logicY=height-y
 if not fog:isCellVisible(x,logicY,-1) then
  return core.encode_flat_state({error='该坐标当前没有视野，请先在游戏地图确认能看到主城'})
 end
 local obj,brief,uid,status=cityAt(x,logicY)
 if not obj then
  return core.encode_flat_state({error=status=='gone' and '该坐标没有玩家主城' or '暂未读到该坐标的主城，请在游戏中查看该区域后重试'})
 end
 if CSLTypes.CommonFunc.isSameUserID(player:getMyTUserID(),uid) then
  return core.encode_flat_state({error='该坐标是自己的主城'})
 end
 if type(brief[5])~='number' or not main.isEnemyLeague(brief[5]) then
  return core.encode_flat_state({error='该坐标上的玩家当前不可讨伐'})
 end
 local shown=CSLTypes.SLGMapUtils.logicToDisplay(obj[1])
 if shown[1]~=x or shown[2]~=y then
  return core.encode_flat_state({error='输入的坐标与主城中心不符，请核对游戏地图上的坐标'})
 end
 return saveTarget(obj,brief,uid,shown)
end

-- Count all native combat slots plus acknowledged teams not yet reflected in the army cache.
local function capacity(league)
 local state=main._myActionState
 local list=state and state[1]==0 and state[2]
 if not list then return {free=false,used=-1,limit=-1,reason='unknown'} end
 local limit=main:getMaxCombateArmyCount()
 if type(limit)~='number' or limit<1 then return {free=false,used=-1,limit=-1,reason='unknown'} end
 local used,seen,blocked=0,{},false
 for i=0,list:get_Count()-1 do
  local a=list:get_Item(i)
  if main.isAttackAimType(a[5]) then used=used+1 end
  seen[a[1]]=true
  local pos=a[13]
  local samePoint=a[5]==6 and a[6]==selected.city or pos and pos[1]==selected.x and pos[2]==selected.y
  -- The native city-detail operation allows another marching attack, but waiting battles and garrisons take priority.
  if samePoint and (a[4]==3 or a[4]==6 or (a[5]==7 and (a[4]==2 or a[4]==9))) then blocked=true end
 end
 for id in pairs(active) do if not seen[id] then used=used+1 end end
 local reason=''
 if type(league)~='number' or not main.isEnemyLeague(league) then reason='enemy'
 elseif used>=limit or main:checkMaxCombateArmyCount() then reason='full'
 elseif blocked then reason='battle'
 elseif main:getAttackCDEndTime()>math.floor(CSLTypes.RefreshTimer.getServerNatureTimeNow()) then reason='cooldown' end
 return {free=reason=='',used=used,limit=limit,reason=reason}
end

function api.capacity()
 local status,league=targetState()
 local data=status=='present' and capacity(league) or {free=false,used=-1,limit=-1,reason=''}
 data.target=status
 return core.encode_flat_state(data)
end

-- The native hero list must match the selected city and ordinary attack mode. Only this helper read is hidden.
local function notify(self,id,rsp,...)
 if not closed and self==scene and id==1060 and querying and type(rsp)=='table' and selected and
    rsp[2]==selected.city and rsp[3]==6 then
  available=rsp
  availableAt=CSLTypes.SLGMainModel.GetMapTimeNow()
  querying=false
  return
 end
 return originalNotify(self,id,rsp,...)
end

function api.query()
 local status,league=targetState()
 if status~='present' or not capacity(league).free then return '{"sent":false}' end
 local t=selected
 assert(not attempting and rawget(scene,'notifyUpdateData')==notify,'讨伐准备状态尚未清除')
 if querying then return '{"sent":true}' end
 available=nil
 querying=true
 CSLTypes.SLGMainController.sendTSLGGetAvailHeroListReq(t.city,6,0,0)
 return '{"sent":true}'
end

-- The native default formation must have enough available soldiers for both positions.
local function soldierAllocation(candidate)
 local options=candidate[2]
 if not options or options:get_Count()==0 then return end
 local option=options:get_Item(0)
 local kind=option[1]
 local n=math.min(main.getMaxSoldierForFight(kind),option[2])
 local barrack=buildings:getTSLGGetBarrackRsp()
 local stock=barrack and barrack[1]==0 and barrack[4]:get_Item(kind)
 if n>=2 and n<=100 and n%1==0 and stock and stock[3][1]>=n then return kind,n end
end

function api.query_status()
 if targetState()~='present' then
  querying=false
  available=nil
  return '{"ready":false,"target_changed":true}'
 end
 local r=available
 if not r then return '{"ready":false}' end
 assert(r[1]==0 and r[4] and r[6]==0 and r[11]==0,'游戏未开放普通讨伐')
 local methods=(package.loaded.SLGChooseHeroItem or require('SLGChooseHeroItem')).__instanceDict
 local options=r[4]
 local eligible={}
 for i=0,options:get_Count()-1 do
  local hero=options:get_Item(i)
  local id=hero[1][1][3]
  local status=methods.getActionState(hero)
  if type(id)=='number' and id%1==0 and id>0 and id<=10000000 and status==0 and not activeHeroes[id] and
     soldierAllocation(hero) then
   eligible[#eligible+1]=string.format('%.0f',id)
  end
 end
 return '{"ready":true,"heroes":['..table.concat(eligible,',')..']}'
end

function api.cancel_query()
 querying=false
 available=nil
 return '{}'
end

-- Reproduce only the client's standard two-slot allocation from the fresh native escort options.
local function defaultSoldiers(kind,n)
 local methods=(package.loaded.SLGChosenSoldier or require('SLGChosenSoldier')).__instanceDict
 local name,schema=debug.getupvalue(methods.initialize,1)
 assert(name=='T_TSoldierInfo' and schema,'原生兵力编队接口已变化')
 local rows=CSLNew(CSLTypes.CSLList)
 for _,left in ipairs({true,false}) do
  local slot={_soldierInfo=CSLNew(schema)}
  methods.setPosition(slot,left)
  slot._soldierInfo[1]=kind
  slot._soldierInfo[2]=math.floor((n+(left and 0 or 1))/2)
  rows:Add(slot._soldierInfo)
 end
 return rows
end

-- Submit only one request at a time while allowing confirmed teams to march together.
function api.depart(hero)
 guard()
 local status,league=targetState()
 if status~='present' or not capacity(league).free then return '{"sent":false}' end
 local t=selected
 assert(not attempting and not activeHeroes[hero],'该武将的讨伐队伍尚未确认归队')
 local now=CSLTypes.SLGMainModel.GetMapTimeNow()
 local r=available
 if not (r and r[1]==0 and r[2]==t.city and r[3]==6 and r[5][1]==t.x and r[5][2]==t.y and
         r[6]==0 and r[11]==0 and now>=availableAt and now-availableAt<=3000) then return '{"sent":false}' end
 local s=core.read_hero_state(hero)
 if not (s.found and s.fresh and s.army_known and not s.busy and s.hero_state==0 and s.remaining_ms<=0) then
  return '{"sent":false}'
 end
 local candidates=r[4]
 local chosen
 for i=0,candidates:get_Count()-1 do
  local h=candidates:get_Item(i)
  if h[1][1][3]==hero then chosen=h;break end
 end
 local itemClass=package.loaded.SLGChooseHeroItem or require('SLGChooseHeroItem')
 if not chosen or itemClass.__instanceDict.getActionState(chosen)~=0 then return '{"sent":false}' end
 local kind,count=soldierAllocation(chosen)
 if not kind then return '{"sent":false}' end
 local soldiers=defaultSoldiers(kind,count)
 local logic=CSLNew(CSLTypes.SLGChooseHeroLogicAttackMainCity)
 logic._scene={getContent=function()return r end,getSelectedHero=function()return chosen end,
               getSoldierInfoList=function()return soldiers end}
 available=nil
 attempting={hero=hero,city=t.city}
 logic:startTrip(false)
 return core.encode_flat_state({sent=true,followers=count})
end

-- Bind only the exact server-acknowledged team; its identity persists until the round is confirmed over.
function api.bind(hero,army)
 guard()
 assert(attempting and attempting.hero==hero and not active[army] and army>0,'讨伐出征回执无法归属')
 active[army]=attempting
 active[army].seen=lastArmyList[army]==true
 activeHeroes[hero]=army
 attempting=nil
 return '{}'
end

-- A matched server refusal means this attempted departure reserved no team.
function api.reject(hero)
 guard()
 assert(attempting and attempting.hero==hero,'讨伐拒绝回执无法归属')
 attempting=nil
 return '{}'
end

local function trackedArmy(id)
 guard()
 local tracked=assert(active[id],'讨伐队伍尚未确认')
 local a=main:getMyArmyInfoByHeroGroupId(tracked.hero)
 if a and a[1]~=id then return nil end
 if a then assert(a[5]==6 and a[6]==tracked.city,'队伍或讨伐目标已变化') end
 return a
end

-- Read native army state locally; the combat-result stream is witnessed by the desktop separately.
function api.watch(id)
 local a=trackedArmy(id)
 local trip=a and a[14]
 return core.encode_flat_state({present=a~=nil,state=a and a[4] or -1,can_skip=main:isSLGMonthCardEnabled()==true,
  ends_ms=trip and tonumber(trip[4]) or 0,now_ms=CSLTypes.SLGMainModel.GetMapTimeNow(),
  confirmed_return=not a and active[id].returnState==main._myActionState and active[id].returnState~=nil})
end

-- The game only offers the ordinary skip of an arrived team. Mark once before invoking its native control.
function api.skip(id)
 local a=trackedArmy(id)
 if targetState()~='present' or not a or a[4]~=3 or active[id].skipped or not main:isSLGMonthCardEnabled() then
  return '{"sent":false}'
 end
 local methods=package.loaded.SLGSitdownPromptDialog or require('SLGSitdownPromptDialog')
 local click
 for i=1,20 do
  local name,value=debug.getupvalue(methods.__instanceDict.Start,i)
  if name=='_Start_b__10_2' then click=value;break end
 end
 assert(type(click)=='function','原生跳过按钮尚未就绪')
 active[id].skipped=true
 click({mTArmyInfo=a})
 return '{"sent":true}'
end

-- Retire a reservation only after a fresh complete army response no longer contains that team.
function api.finish(id)
 local a=trackedArmy(id)
 if a then return '{"released":false}' end
 local team=active[id]
 if not team.returnState or team.returnState~=main._myActionState then
  local s=core.read_hero_state(team.hero)
  if not s.fresh or not s.army_known then return '{"released":false}' end
 end
 activeHeroes[active[id].hero]=nil
 active[id]=nil
 return '{"released":true}'
end

function api.close()
 closed=true
 if rawget(scene,'notifyUpdateData')==notify then rawset(scene,'notifyUpdateData',rawNotify) end
 if rawget(main,'notifyStateChange')==armyStateChanged then rawset(main,'notifyStateChange',rawArmyState) end
 REA_PLAYER_ASSAULT_RETURN_SEQ=nil
end

rawset(scene,'notifyUpdateData',notify)
rawset(main,'notifyStateChange',armyStateChanged)
REA_PLAYER_ASSAULT=api
return 'player_assault_installed'
