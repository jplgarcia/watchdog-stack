-- Preflight for crisium as a sentinel: reads the application's template hash before crisium starts.
--
-- Usage: lua5.4 preflight.lua RPC APPLICATION
--
-- It fails when the RPC does not answer or the address is not an application (no getTemplateHash()), so
-- a wrong RPC_URL or APPLICATION stops the container with one clear line. On success it prints the
-- template hash, which the entrypoint hands to the anomaly handler. crisium itself stores the epoch-0
-- checkpoint from the template and refuses a template with another hash.
local evmu = require("cartesi.evmu")
local rpc_client = require("crisium.rpc")

local rpc, app = table.unpack(arg)
assert(rpc and app, "usage: preflight.lua RPC APPLICATION")
app = app:lower()
if not app:match("^0x%x+$") or #app ~= 42 then
    io.stderr:write(string.format("APPLICATION is not an address: %s\n", app))
    os.exit(2)
end

local chain = rpc_client.new(rpc, 30)
local ok, hash = pcall(function()
    return assert(chain:call(app, evmu.encode_calldata_hex("getTemplateHash()", {})))
end)
if not ok or type(hash) ~= "string" or not hash:match("^0x%x+$") or #hash ~= 66 then
    io.stderr:write(
        string.format(
            "getTemplateHash() failed on %s: %s\n",
            app,
            ok and ("unexpected answer " .. tostring(hash)) or tostring(hash)
        )
    )
    os.exit(2)
end
hash = hash:lower()
io.stderr:write(string.format("preflight ok: application %s, template %s\n", app, hash))
print(hash)
