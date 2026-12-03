-- Observe native main-city requests and replies. Only the worker may explicitly start a write.
if REA_CITY_REPAIR then REA_CITY_REPAIR.close() end
local api = {}
local mm = CSLTypes.ModelManager.sharedInstance()
local world = mm:getModel(CSLTypes.SLGMainModel)
local map = mm:getModel(CSLTypes.SLGMapObjectModel)
local controller = CSLTypes.SLGBuildingsController.getInstance()
local proto = CSLTypes.ProtoController
local addCallbackNew, setCallback = proto.addRecvCallbackNew, proto.setRecvCallback
local sender = assert(package.loaded.MsgManager)
sender = sender.__instanceDict or sender
local decoder = assert(package.loaded.MsgDecoder)
local send, sendLua, decodePush = sender.sendData, sender.sendDataLua, decoder.decodePushMessage
local codes = {query=11081, repair=11082, speed=11096}
local viewCode = 11016
local counts = {[11081]=0, [11082]=0, [11096]=0}
local listeners = {}
local pending, result, approval, owned
local garrisonRead=false
local attack = 0
local lastPush
local defenceBaseline
local active = true

-- Resolve the same primary city through both native query and write paths before allowing a request.
local function context()
 assert(REA_HELPER_SESSION_VALID and REA_HELPER_SESSION_VALID(), 'Account session changed; reconnect the helper')
 assert(world:getSignedMapTypeID()==1, '当前地图不支持自动修城')
 local detail = map:getMyMainCityDetailInfo()
 local city = map:getMyMainCityId()
 local mapId = world:getCurrentMapId()
 local queried = detail and detail[3] and detail[3][9] and detail[3][9][2]
 assert(tonumber(mapId) and tonumber(mapId)>0 and tonumber(city) and tonumber(city)>0 and
        tostring(city)==tostring(queried), '当前地图或主城尚未确认')
 return tostring(city), tostring(mapId)
end

-- Project only validated public defence fields and the actual diamond reduction from the reply.
local function snapshot(rsp)
 local info = rsp[2]
 local building, value = info and info[1], info and info[2]
 if not building or not value then return nil end
 local r = {current=value[1], maximum=value[2], repairs=value[3],
            remaining=value[4], seconds=value[6], building=building[2]}
 for _,v in pairs(r) do
  if type(v)~='number' or v<0 or v>2147483647 or v%1~=0 then return nil end
 end
 if not (r.current and r.maximum and r.repairs and r.remaining and r.seconds and r.building) or
    r.maximum<=0 or r.current>r.maximum then return nil end
 local goods = rsp[3]
 local diamond = goods and goods[3]
 if type(diamond)=='number' and diamond>=0 and diamond<=2147483647 and diamond%1==0 then r.diamond=diamond end
 return r
end

-- The native ordinary request serializes its default repair-items vector even when it is empty.
local function noRepairItems(items)
 return items==nil or (type(items.get_Count)=='function' and items:get_Count()==0)
end

-- Keep normal game sends intact. Any overlap invalidates the helper's write authorization.
local function track(id, body)
 id = tonumber(id)
 if not active or counts[id]==nil then return end
 counts[id] = counts[id]+1
 if owned and pending and pending.code==id and not pending.sent then
  pending.sent = true
  -- Check the native sender still uses the queried own city and ordinary repair arguments.
  if (pending.kind~='speed' and (not body or tostring(body[1])~=pending.city)) or
     (pending.kind=='repair' and (body[2]~=0 or not noRepairItems(body[3]))) then
   pending.conflict=true
  end
 elseif pending and (id==pending.code or id~=codes.query) then
  pending.conflict = true
  approval = nil
 elseif id~=codes.query then
  approval = nil
 end
end

local function sendWrapper(id, body, noEncrypt)
 if not pcall(track,id,body) and pending then pending.conflict=true end
 return send(id, body, noEncrypt)
end

local function sendLuaWrapper(id, body, noEncrypt)
 if not pcall(track,id,body) and pending then pending.conflict=true end
 return sendLua(id, body, noEncrypt)
end

-- A delivered attack notice can wake a read only. Its body never authorizes a write.
local function pushWrapper(message)
 local body = decodePush(message)
 pcall(function()
  if active and tonumber(message[2])==100021 and body and tonumber(body[1])==41 then
   local sentAt = tostring(body[4] or '')
   if sentAt=='' or sentAt=='0' or sentAt~=lastPush then
    attack=attack+1
    lastPush=sentAt
   end
  end
 end)
 return body
end

-- Use the latest reply or own-city update as a baseline; repeated notifications cannot wake another check.
local function rememberDefence(city, mapId, value, fromView)
 local previous=defenceBaseline
 if fromView and previous and previous.city==city and previous.map==mapId and value<previous.value then
  attack=attack+1
 end
 defenceBaseline={city=city, map=mapId, value=value}
end

-- Ground-world combat can update the visible own city without sending a separate attack notice.
local function onView(_, rsp)
 if not active then return end
 pcall(function()
  if not rsp or rsp[1]~=2 then return end -- Native object update; additions and removals are ignored.
  local view=rsp[2]
  local cities=view and view[4] -- vecMainCities in native Lua declaration order.
  if not cities or cities:get_Count()==0 then return end
  local city,mapId=context()
  for i=0,cities:get_Count()-1 do
   local entry=cities:get_Item(i)
   local object=entry and entry[1]
   if object and tostring(object[2])==city then
    local value=entry[10] -- iCityDefenceValue; -1 means unavailable.
    if type(value)=='number' and value>=0 and value<=2147483647 and value%1==0 then
     rememberDefence(city,mapId,value,true)
    end
    return
   end
  end
 end)
end

-- A single observed send must match one fresh native reply, with no other city write in flight.
local function receive(witness, rsp)
 if not active then return end
 local code = witness.code
 local before = counts[code]
 if before>0 then counts[code]=before-1 end
 if code==codes.query and counts[code]==0 then garrisonRead=false end
 if not pending or pending.code~=code then
  if code~=codes.query and before==0 then
   approval=nil
   if pending then pending.conflict=true end
  end
  return
 end
 local request = pending
 pending=nil
 if not request.sent or request.conflict or before~=1 then
  approval=nil
  result={error='ambiguous'}
  return
 end
 local ok, city, mapId = pcall(context)
 local ret = rsp and rsp[1]
 if not ok or city~=request.city or mapId~=request.map or type(ret)~='number' or ret%1~=0 then
  approval=nil
  result={error='stale'}
  return
 end
 local state = ret==0 and snapshot(rsp) or nil
 if ret==0 and not state then
  approval=nil
  result={error='invalid'}
  return
 end
 result={ret=ret, state=state}
 if state then rememberDefence(city,mapId,state.current,false) end
 if state and request.kind~='speed' then
  approval={kind=request.kind, city=city, map=mapId, state=state, attack=attack,
            time=CSLTypes.SLGMainModel.GetMapTimeNow()}
 end
end

-- Diagnostics must never interrupt the game's original response dispatcher.
local function onReply(witness, rsp)
 local matches = pending and pending.code==witness.code
 if not pcall(receive,witness,rsp) and matches then
  pending, approval = nil, nil
  result={error='invalid'}
 end
end

-- Register after the game's own callback so the native model and dialogs still receive their replies first.
local function attachObserver(w)
 local handlers=assert(proto.recvSwitch:get(w.code),'城防原生回包入口不可用')
 if w.handler and handlers==w.handlers and handlers:Contains(w.handler) then return end
 local offset=handlers:get_Count()
 proto.addRecvCallback(w.code, CSLNewfunc(w,w.observe))
 w.handlers=handlers
 w.handler=assert(handlers:get_Item(offset),'城防回包监听未安装')
end

-- Native controller initialization clears these lists. Reattach before returning to the game dispatcher.
local function restoreAfterReplacement(register,id,callback)
 local result=register(id,callback)
 local w=listeners[tonumber(id)]
 if active and w then pcall(attachObserver,w) end
 return result
end

local function addCallbackNewWrapper(id,callback)
 return restoreAfterReplacement(addCallbackNew,id,callback)
end

local function setCallbackWrapper(id,callback)
 return restoreAfterReplacement(setCallback,id,callback)
end

-- If a listener was removed outside the native registration path, surface the fault before waiting or writing.
local function checkListeners()
 for _,w in pairs(listeners) do
  assert(proto.recvSwitch:get(w.code)==w.handlers and w.handlers:Contains(w.handler),
         '城防回包监听已中断，请重新连接助手')
 end
end

-- Reset the current authorization without forgetting native requests that may still be outstanding.
function api.reset()
 pending, result, approval = nil, nil, nil
 return '{"reset":true}'
end

-- Revalidate the current scene and consume a fresh authorization before each native write.
function api.start(kind)
 local city, mapId = context()
 local code = assert(codes[kind], 'Unknown city repair operation')
 assert(active and sender.sendData==sendWrapper and CSLTypes.MsgManager.sendData==sendWrapper and not pending,
        '城防请求正在处理中或监听失效')
 if sendLua then assert(sender.sendDataLua==sendLuaWrapper, '城防发送监听失效') end
 checkListeners()
 assert(counts[code]==0, '已有同类城防请求，等待结果后再检查')
 if kind~='query' then
  assert(counts[codes.repair]==0 and counts[codes.speed]==0, '已有修城或加速请求，未发送')
  local a=approval
  local now=CSLTypes.SLGMainModel.GetMapTimeNow()
  assert(a and a.city==city and a.map==mapId, '本次城防操作没有匹配的授权')
  -- A new attack queues a recheck on the worker. It does not cancel a fresh ordinary repair.
  if now<a.time or now-a.time>8000 or (kind=='speed' and a.attack~=attack) then
   -- No native send has been attempted. The worker can safely obtain a new snapshot.
   approval=nil
   return '{"sent":false,"reason":"stale_defence"}'
  end
  local s=a.state
  if kind=='repair' then
   assert(a.kind=='query' and s.current<s.maximum and s.repairs>0 and s.building~=1 and
          s.remaining==0 and s.seconds==0, '服务器城防状态不允许开始修复')
  else
   assert(a.kind=='repair' and s.remaining>0 and s.seconds*1000>now-a.time, '本轮没有仍在进行的普通修复')
  end
 end
 approval, result = nil, nil
 pending={kind=kind, code=code, city=city, map=mapId}
 owned=true
 local ok, err=pcall(function()
  if kind=='query' then controller:sendTSLGGetDefenceInfoReq()
  elseif kind=='repair' then controller:sendTSLGCityDefenceRepairReq(0, nil)
  else controller:sendTSLGCityDefenceSpeedUpReq() end
 end)
 owned=false
 if not ok then error(err) end
 assert((pending and pending.sent) or result, '未观察到原生城防发送')
 return '{"sent":true}'
end

-- Read the latest observed result and push generation without querying the server.
function api.status()
 context()
 checkListeners()
 local parts={string.format('"attack":%d,"write_pending":%s,"garrison_pending":%s', attack,
   tostring(counts[codes.repair]>0 or counts[codes.speed]>0),tostring(garrisonRead))}
 if result then
  if result.error then parts[#parts+1]='"error":"'..result.error..'"'
  else
   parts[#parts+1]=string.format('"ret":%d',result.ret)
   local s=result.state
   if s then
    parts[#parts+1]=string.format('"city":{"current":%d,"maximum":%d,"repairs":%d,"remaining":%d,"seconds":%d,"building":%d}',
      s.current,s.maximum,s.repairs,s.remaining,s.seconds,s.building)
    if s.diamond then parts[#parts+1]=string.format('"diamond":%d',s.diamond) end
   end
  end
 end
 return '{'..table.concat(parts,',')..'}'
end

-- Share the current city anchor and attack counter without changing the repair scheduler.
function api.garrison_anchor()
 local city,mapId=context()
 return tonumber(city),mapId,attack
end

-- A defence read used by garrison still participates in the native overlap checks for repair.
function api.garrison_probe()
 context()
 checkListeners()
 if pending or counts[codes.query]~=0 or counts[codes.repair]~=0 or counts[codes.speed]~=0 then return false end
 garrisonRead=true
 controller:sendTSLGGetDefenceInfoReq()
 if counts[codes.query]==0 then garrisonRead=false end
 return true
end

-- Detach just these observers and restore wrappers only while the adapter still owns them.
function api.close()
 active=false
 api.reset()
 if sender.sendData==sendWrapper then sender.sendData=send end
 if sender.sendDataLua==sendLuaWrapper then sender.sendDataLua=sendLua end
 if decoder.decodePushMessage==pushWrapper then decoder.decodePushMessage=decodePush end
 if proto.addRecvCallbackNew==addCallbackNewWrapper then proto.addRecvCallbackNew=addCallbackNew end
 if proto.setRecvCallback==setCallbackWrapper then proto.setRecvCallback=setCallback end
 for _,w in pairs(listeners) do
  if w.handler then pcall(w.handlers.Remove,w.handlers,w.handler) end
 end
end

local ok, err=pcall(function()
 assert(type(send)=='function' and send==CSLTypes.MsgManager.sendData and type(decodePush)=='function'
        and type(addCallbackNew)=='function',
        '城防原生接口未就绪')
 local observers={[codes.query]=onReply, [codes.repair]=onReply, [codes.speed]=onReply, [viewCode]=onView}
 for code, observe in pairs(observers) do
  local w={code=code,observe=observe}
  listeners[code]=w
  attachObserver(w)
 end
 proto.addRecvCallbackNew=addCallbackNewWrapper
 if type(setCallback)=='function' then proto.setRecvCallback=setCallbackWrapper end
 sender.sendData=sendWrapper
 if sendLua then sender.sendDataLua=sendLuaWrapper end
 decoder.decodePushMessage=pushWrapper
end)
if not ok then api.close(); error(err) end
REA_CITY_REPAIR=api
return 'city_repair_installed'
