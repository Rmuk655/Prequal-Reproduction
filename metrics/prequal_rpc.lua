local rpc = Proto("prequal", "Prequal RPC")
local names = {[1]="QUERY", [2]="QUERY_RESP", [3]="PROBE", [4]="PROBE_RESP",
               [5]="HEALTH", [6]="HEALTH_RESP", [7]="TELEMETRY", [8]="TELEMETRY_RESP"}
local f = {
    kind=ProtoField.uint8("prequal.type", "Message type", base.DEC, names),
    id=ProtoField.uint64("prequal.request_id", "Request ID", base.DEC),
    length=ProtoField.uint32("prequal.payload_length", "Payload bytes", base.DEC),
    backend=ProtoField.uint16("prequal.backend", "Backend index", base.DEC),
    rif=ProtoField.uint32("prequal.rif", "RIF", base.DEC),
    latency=ProtoField.uint64("prequal.latency_us", "Server latency (us)", base.DEC),
    bad=ProtoField.string("prequal.bad_frame", "Undecodable RPC bytes")
}
rpc.fields = f
rpc.prefs.first_port = Pref.uint("First backend port", 19000, "First TCP port")
rpc.prefs.server_count = Pref.uint("Backend count", 100, "Consecutive backend ports")
local ports = DissectorTable.get("tcp.port")
local first, count = 19000, 100
function rpc.prefs_changed()
    for port=first,first+count-1 do ports:remove(port, rpc) end
    first, count = rpc.prefs.first_port, rpc.prefs.server_count
    for port=first,first+count-1 do ports:add(port, rpc) end
end
local function valid(kind, length)
    return (kind == 1 and length == 8) or (kind == 2 and length == 21)
        or ((kind == 3 or kind == 5 or kind == 7) and length == 0)
        or (kind == 4 and (length == 12 or length == 13))
        or (kind == 6 and length == 1) or (kind == 8 and length == 32)
end
local function pdu_length(tvb, pinfo, offset)
    local kind, length = tvb(offset, 1):uint(), tvb(offset+9, 4):uint()
    if not valid(kind, length) then return tvb:len()-offset end
    return 13+length
end
local function dissect_pdu(tvb, pinfo, tree)
    local item = tree:add(rpc, tvb())
    local kind, length = tvb(0, 1):uint(), tvb(9, 4):uint()
    if not valid(kind, length) then
        item:add(f.bad, "Invalid header or capture began partway through an RPC")
        return tvb:len()
    end
    local port = kind % 2 == 1 and tonumber(pinfo.dst_port) or tonumber(pinfo.src_port)
    item:add(f.kind, tvb(0, 1))
    item:add(f.id, tvb(1, 8))
    item:add(f.length, tvb(9, 4))
    item:add(f.backend, port-first):set_generated()
    pinfo.cols.protocol = "PREQUAL"
    pinfo.cols.info:append(" " .. names[kind] .. " backend=" .. port-first)
    if kind == 2 then
        item:add(f.latency, tvb(14, 8))
        item:add(f.rif, tvb(22, 4))
    elseif kind == 4 then
        item:add(f.rif, tvb(13, 4))
        item:add(f.latency, tvb(17, 8))
    elseif kind == 8 then
        item:add(f.rif, tvb(37, 4))
    end
    return tvb:len()
end
function rpc.dissector(tvb, pinfo, tree)
    if tvb:len() == 0 then return end
    dissect_tcp_pdus(tvb, tree, 13, pdu_length, dissect_pdu, true)
end
for port=first,first+count-1 do ports:add(port, rpc) end
