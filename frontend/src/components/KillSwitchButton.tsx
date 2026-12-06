import { Button, Modal, message } from "antd";
import { setKillSwitch } from "../api/client";

export default function KillSwitchButton({ active }: { active: boolean }) {
  const onClick = () => {
    Modal.confirm({
      title: active ? "解除全局急停？" : "确认一键全局急停？",
      content: active
        ? "解除后仍需满足 Ready / 风控条件才会允许新开仓。"
        : "将停止新开仓并取消未成交开仓委托，但不会自动平掉已有持仓。",
      okType: active ? "default" : "danger",
      onOk: async () => {
        await setKillSwitch(!active);
        message.success(active ? "急停已解除" : "急停已生效");
      },
    });
  };
  return (
    <Button danger={!active} type={active ? "default" : "primary"} onClick={onClick}>
      {active ? "解除急停" : "一键全局急停 (Kill Switch)"}
    </Button>
  );
}
