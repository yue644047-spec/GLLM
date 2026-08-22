# 知识大脑 License 生成器

## 组件

- \`keygen_gui.py\` —— 图形界面生成器（pywebview）
- \`licgen.py\` —— 签发/验证核心库（Ed25519 非对称签名）
- \`master_key.pem\` —— 主私钥（**绝密，立即备份，泄露=可被伪造授权**）
- \`LicenseGenerator.exe\` —— 打包产物（dist\，与 master_key.pem 同目录使用）

## 使用

1. 双击 \`生成器.bat\`（源码模式）或 \`dist\LicenseGenerator.exe\`（打包模式）
2. 填写客户名称、授权期限（永久/限时）、功能模块、数量 → 生成授权
3. 导出 \`.lic\` 文件：发给客户放到知识大脑程序目录，或把序列号发给客户
4. 客户端验证公钥已内嵌于 \`KnowledgeBrainClient.exe\`（软授权：无效/过期弹窗告警、演示模式继续运行）

## 技术说明

- Ed25519：生成器持私钥签发，客户端仅内嵌公钥验证，无法伪造
- 授权内容：客户名称 / 功能模块 / 到期日 / 签发日 / 随机 nonce
- 输出：.lic 文本文件 + KB2-XXXXX-... 序列号，两者等价
- 更换主私钥后，必须同步替换客户端内嵌的 LICENSE_PUBKEY_HEX 并重新打包客户端

## 备份与安全

- master_key.pem 请复制到离线介质保存；丢失后旧授权无法续签、无法换发
- 客户端为软授权（仅提示不阻断）；如需硬授权（无效即退出），把 client.py 中
  \`check_license()\` 结果改为 \`_fatal()\` 即可
