/** preload：只暴露最小原生能力（文件夹选择 + 平台标记），contextIsolation 下前端经 window.jiansuo 访问。 */
import { contextBridge, ipcRenderer } from "electron";

contextBridge.exposeInMainWorld("jiansuo", {
  isDesktop: true,
  pickFolder: (): Promise<string | null> => ipcRenderer.invoke("pick-folder"),
});
