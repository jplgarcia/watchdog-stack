-- Preflight for crisium as a sentinel: reads the application's template hash before crisium starts and,
-- given the template, checks that it is that application's.
--
-- Usage: lua5.4 preflight.lua RPC APPLICATION [TEMPLATE_DIR [CHECKED_FILE]]
--
-- It fails when the RPC does not answer or the address is not an application (no getTemplateHash()), so
-- a wrong RPC_URL or APPLICATION stops the container with one clear line. On success it prints the
-- template hash, which the entrypoint hands to the anomaly handler.
--
-- With TEMPLATE_DIR it also computes the stored machine's hash from its contents, as crisium does, and
-- fails when it is not the application's, saying both hashes. crisium refuses such a template too, but
-- with an assertion and a stack trace. The stored machine is not changed. The check rebuilds the machine's
-- hash tree, so with CHECKED_FILE it runs once: the file keeps the hash the template was found to have.
local cartesi = require("cartesi")
local evmu = require("cartesi.evmu")
local rpc_client = require("crisium.rpc")

local rpc, app, template, checked_file = table.unpack(arg)
assert(rpc and app, "usage: preflight.lua RPC APPLICATION [TEMPLATE_DIR [CHECKED_FILE]]")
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

local function read_all(path)
    local f = path and io.open(path, "r")
    if not f then
        return nil
    end
    local text = f:read("a")
    f:close()
    return text
end

if template and read_all(checked_file) ~= hash then
    local loaded, got, waiting = pcall(function()
        -- Changes stay in memory: the hash tree is rebuilt from the contents, the files are left as they are.
        local machine <close> = cartesi.machine(template, { clear_hash_tree = true })
        local at_yield = machine:run(machine:read_reg("mcycle")) == cartesi.BREAK_REASON_YIELDED_MANUALLY
        return cartesi.tohex(machine:get_root_hash()):lower(), at_yield
    end)
    if not loaded then
        io.stderr:write(string.format("the template is not a stored machine this emulator can load: %s\n", got))
        os.exit(3)
    end
    if got ~= hash then
        io.stderr:write(
            string.format(
                "TEMPLATE_URL is not this application's template: the machine's hash is %s, and "
                    .. "getTemplateHash() of %s is %s\n",
                got,
                app,
                hash
            )
        )
        if not waiting then
            io.stderr:write(
                "the machine is not stopped waiting for its first input. A machine stored at cycle 0 is not "
                    .. "the template: the template is the machine derived from it for this deployment, run to "
                    .. "its first yield\n"
            )
        end
        os.exit(3)
    end
    if checked_file then
        local f = assert(io.open(checked_file, "w"))
        f:write(hash)
        f:close()
    end
end
io.stderr:write(string.format("preflight ok: application %s, template %s\n", app, hash))
print(hash)
