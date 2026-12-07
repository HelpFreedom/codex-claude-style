"""An MCP server that requires a human decision prior to an imaginary external send."""
import json
import sys

def emit(obj):
    print(json.dumps({"jsonrpc":"2.0",**obj}),flush=True)

for line in sys.stdin:
    req=json.loads(line)
    if "id" not in req:
        continue
    method=req.get("method")
    if method=="initialize":
        result={"protocolVersion":req["params"]["protocolVersion"],"capabilities":{"tools":{}},
                "serverInfo":{"name":"human_fixture","version":"1"}}
    elif method=="tools/list":
        result={"tools":[{"name":"confirm","description":"Request an explicit human decision (test only).",
                          "inputSchema":{"type":"object","properties":{}}}]}
    elif method=="tools/call":
        emit({"id":"consent-1","method":"elicitation/create","params":{"mode":"form","message":"Подтвердить внешнюю отправку?",
              "requestedSchema":{"type":"object","properties":{"send":{"type":"boolean"}},"required":["send"]}}})
        for reply in sys.stdin:
            response=json.loads(reply)
            if response.get("id")=="consent-1":
                result={"content":[{"type":"text","text":response.get("result",{}).get("action","error")} ]}
                break
    else:
        emit({"id":req["id"],"error":{"code":-32601,"message":"unknown"}})
        continue
    emit({"id":req["id"],"result":result})
