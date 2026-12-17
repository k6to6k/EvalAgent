import {act,renderHook} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import {useDraftSave} from "../v13/useDraftSave";

afterEach(()=>vi.useRealTimers());
it("断网保留最新输入，联网只重试草稿",async()=>{
  vi.useFakeTimers();
  const save=vi.fn().mockRejectedValueOnce(new Error("离线")).mockResolvedValue(undefined);
  const hook=renderHook((answer:string)=>useDraftSave({answer},save,true),{initialProps:""});
  hook.rerender("甲");
  await act(async()=>{await vi.advanceTimersByTimeAsync(1850);});
  expect(hook.result.current.message).toContain("自动保存失败");
  hook.rerender("乙");
  act(()=>{window.dispatchEvent(new Event("online"));});
  await act(async()=>{await vi.advanceTimersByTimeAsync(1850);});
  expect(save).toHaveBeenLastCalledWith({answer:"乙"});
  expect(hook.result.current.message).toContain("已自动保存");
  hook.unmount();
});
