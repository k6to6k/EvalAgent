import {useState} from "react";
import {useQueryClient} from "@tanstack/react-query";
import {apiV2} from "./api";
export function useV13Command() {
  const client = useQueryClient();
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const [success, setSuccess] = useState("");
  async function run(path: string, body: unknown): Promise<Record<string, unknown> | undefined> {
    setPending(true); setError(null); setSuccess("");
    try {
      const result = await apiV2<Record<string, unknown>>(path, { method: "POST", body });
      await client.invalidateQueries({ queryKey: ["v13"] });
      setSuccess("处理记录已封存，当前状态以服务端核对结果为准。");
      return result;
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error("操作失败"));
    } finally { setPending(false); }
  }
  return { run, pending, error, success, setError };
}
