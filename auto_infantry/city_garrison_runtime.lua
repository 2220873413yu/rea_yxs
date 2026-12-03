-- Use the native own-city defence roster and ordinary garrison chooser.
if REA_CITY_GARRISON then REA_CITY_GARRISON.close() end
local api={}
local core=assert(REA_AUTO_INFANTRY)
local defence=assert(REA_CITY_REPAIR)
local mm=CSLTypes.ModelManager.sharedInstance()
local main=mm:getModel(CSLTypes.SLGMainModel)
local player=mm:getModel(CSLTypes.MainModel)
local buildings=mm:getModel(CSLTypes.SLGBuildingsModel)
local scene=CSLTypes.SceneNotifier.getInstance()
local city,mapId=defence.garrison_anchor()
local lastResponse=buildings:getTSLGGetDefenceInfoRsp()
local snapshot,seenArmy
local seq=0
local rawNotify,notify
local available,availableAt

-- Recheck the city and session before allowing either lookup or dispatch.
local function anchor()
 local current,map,attack=defence.garrison_anchor()
 assert(current==city and map==mapId,'当前主城已变化，请重新读取账号')
 return attack,CSLTypes.SLGMainModel.GetMapTimeNow()
end

-- Only the owner's entry counts as occupied. Ally entries are left alone.
local function readDefenders(rsp)
 local info=rsp and rsp[1]==0 and rsp[2]
 local roster=info and info[3] and info[3][2]
 local own=player:getMyTUserID()
 if not roster or not own then return end
 local result={occupied=false}
 -- The native dictionary key view exposes an enumerator rather than list indexing.
 for _,key in CSLEach(roster:get_Keys():GetEnumerator()) do
  local army=roster:get_Item(key)
  local uid=army and army[3] and army[3][1]
  if not uid then return end
  if CSLTypes.CommonFunc.isSameUserID(uid,own) then
   local hero=army[15] and army[15][1]
   if result.occupied or type(hero)~='number' or hero<=0 or type(army[1])~='number' or army[1]<=0 then return end
   result={occupied=true,hero_id=hero,army_id=army[1],power=army[10] or 0,until_ms=army[11] or 0}
  end
 end
 return result
end

-- Observe successful native defence responses and flag an early read when a known guard disappears from own armies.
local function status()
 local attack,now=anchor()
 local response=buildings:getTSLGGetDefenceInfoRsp()
 if response~=lastResponse then
  lastResponse=response
  seq=seq+1
  snapshot=readDefenders(response)
  if snapshot then snapshot.at,snapshot.attack=now,attack end
 end
 local armies=main._myActionState
 local list=armies and armies[1]==0 and armies[2]
 local incoming,missing=false,false
 if list and snapshot and snapshot.occupied then
  local current=main:getMyArmyInfoByHeroGroupId(snapshot.hero_id)
  if current and current[1]==snapshot.army_id and current[5]==7 and current[6]==city and current[4]==6 then
   seenArmy=snapshot.army_id
  elseif seenArmy==snapshot.army_id then
   missing=true
  end
 end
 if list then
  for i=0,list:get_Count()-1 do
   local a=list:get_Item(i)
   if a[5]==7 and a[6]==city and a[4]~=7 and a[4]~=9 and a[4]~=10 then incoming=true end
  end
 end
 local fresh=not not (snapshot and snapshot.attack==attack and now>=snapshot.at and now-snapshot.at<=8000)
 return {attack=attack,seq=seq,city=city,known=snapshot~=nil,fresh=fresh,incoming=incoming,
         missing=missing,occupied=snapshot and snapshot.occupied or false,
         hero_id=snapshot and snapshot.hero_id or 0,army_id=snapshot and snapshot.army_id or 0,
         power=snapshot and snapshot.power or 0,until_ms=snapshot and snapshot.until_ms or 0,now_ms=now}
end

function api.status()
 local state=status()
 if state.occupied then state.name=core.read_hero_state(state.hero_id).name end
 return core.encode_flat_state(state)
end

function api.probe()
 anchor()
 return core.encode_flat_state({sent=defence.garrison_probe()})
end

local function restoreNotifier()
 if notify and rawget(scene,'notifyUpdateData')==notify then rawset(scene,'notifyUpdateData',rawNotify) end
 rawNotify,notify=nil,nil
end

-- Capture only this one matched city chooser response and preserve the existing notifier chain.
function api.prepare()
 local s=status()
 if not s.fresh or s.occupied or s.incoming then return '{"sent":false}' end
 restoreNotifier()
 available=nil
 rawNotify=rawget(scene,'notifyUpdateData')
 local previous=scene.notifyUpdateData
 notify=function(self,id,rsp,...)
  if self==scene and id==1060 and type(rsp)=='table' and rsp[2]==city and rsp[3]==7 then
   available=rsp
   availableAt=CSLTypes.SLGMainModel.GetMapTimeNow()
   restoreNotifier()
   return
  end
  return previous(self,id,rsp,...)
 end
 rawset(scene,'notifyUpdateData',notify)
 CSLTypes.SLGMainController.sendTSLGGetAvailHeroListReq(city,7,0,0)
 return '{"sent":true}'
end

-- The first native soldier option follows the same default two-slot split as the in-game chooser.
local function soldierCount(candidate)
 local list=candidate[2]
 if not list or list:get_Count()==0 then return end
 local option=list:get_Item(0)
 local kind=option[1]
 local n=math.min(main.getMaxSoldierForFight(kind),option[2])
 local barrack=buildings:getTSLGGetBarrackRsp()
 local stock=barrack and barrack[1]==0 and barrack[4]:get_Item(kind)
 if n>=2 and n<=100 and n%1==0 and stock and stock[3][1]>=n then return kind,n end
end

-- Rank only ready heroes accepted by the native garrison chooser, including its star requirement.
local function pickHero(s)
 local r=available
 if not r or not s.fresh or s.occupied or s.incoming or s.now_ms<availableAt or s.now_ms-availableAt>3000 then return end
 assert(r[1]==0 and r[4] and r[6]==0 and r[11]==0,'游戏未开放普通主城驻守')
 local methods=(package.loaded.SLGChooseHeroItem or require('SLGChooseHeroItem')).__instanceDict
 local stars=CSLTypes.GlobalVariable.getHeroStarLimiteForGarrison()
 local list=r[4]
 local best,bestId,bestPower
 for i=0,list:get_Count()-1 do
  local hero=list:get_Item(i)
  local brief=hero[1][1]
  local id,power=brief[3],hero[4]
  if type(id)=='number' and id>0 and type(power)=='number' and power>0 and brief[2]>=stars and
     (not best or power>bestPower or (power==bestPower and id<bestId)) and
     methods.getActionState(hero)==0 and soldierCount(hero) then
   local state=core.read_hero_state(id)
   if state.found and state.fresh and state.army_known and not state.busy and state.hero_state==0 and state.remaining_ms<=0 then
    best,bestId,bestPower=hero,id,power
   end
  end
 end
 return best,bestId,bestPower
end

function api.prepared()
 local s=status()
 if not available then return '{"ready":false}' end
 local _,id=pickHero(s)
 return core.encode_flat_state({ready=true,hero_id=id or 0,city=city})
end

function api.cancel()
 restoreNotifier()
 available=nil
 return '{}'
end

-- Check the empty slot and selected hero again on the same game callback that submits the native action.
function api.depart(id)
 local s=status()
 local picked,pickedId=pickHero(s)
 if not picked or pickedId~=id then return '{"sent":false}' end
 local kind,n=soldierCount(picked)
 if not kind then return '{"sent":false}' end
 local methods=(package.loaded.SLGChosenSoldier or require('SLGChosenSoldier')).__instanceDict
 local label,schema=debug.getupvalue(methods.initialize,1)
 assert(label=='T_TSoldierInfo' and schema,'原生驻守编队接口已变化')
 local rows=CSLNew(CSLTypes.CSLList)
 for _,left in ipairs({true,false}) do
  local slot={_soldierInfo=CSLNew(schema)}
  methods.setPosition(slot,left)
  slot._soldierInfo[1]=kind
  slot._soldierInfo[2]=math.floor((n+(left and 0 or 1))/2)
  rows:Add(slot._soldierInfo)
 end
 local r=available
 local logic=CSLNew(CSLTypes.SLGChooseHeroLogicDefenceMainCity)
 logic._scene={getContent=function()return r end,getSelectedHero=function()return picked end,
               getSoldierInfoList=function()return rows end}
 available=nil
 logic:startTrip(false)
 return '{"sent":true}'
end

function api.close()
 api.cancel()
end

REA_CITY_GARRISON=api
return 'city_garrison_installed'
