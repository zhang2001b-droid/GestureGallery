#!/usr/bin/env bash
# 生成并导入本地自签名代码签名证书（一次性）。
# 之后用 GG_SIGN_IDENTITY="<证书名>" ./build_app.sh 打包，重打包不再掉 TCC 授权。
set -euo pipefail

NAME="${1:-GestureGallery Local Signing}"
KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "1/4 生成密钥与自签名证书：$NAME"
/usr/bin/openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
  -keyout "$TMP/key.pem" -out "$TMP/cert.pem" \
  -subj "/CN=$NAME" \
  -addext "basicConstraints=critical,CA:false" \
  -addext "keyUsage=critical,digitalSignature" \
  -addext "extendedKeyUsage=critical,codeSigning"

echo "2/4 打包成 p12"
/usr/bin/openssl pkcs12 -export -inkey "$TMP/key.pem" -in "$TMP/cert.pem" \
  -out "$TMP/id.p12" -passout pass:gg

echo "3/4 导入登录钥匙串（允许 codesign 使用该私钥）"
/usr/bin/security import "$TMP/id.p12" -k "$KEYCHAIN" -P gg \
  -T /usr/bin/codesign -T /usr/bin/security

echo "4/4 设为信任（用户域；可能弹一次系统密码/允许）"
/usr/bin/security add-trusted-cert -r trustRoot -k "$KEYCHAIN" "$TMP/cert.pem" || {
  echo "提示：自动信任失败，可在「钥匙串访问」里手动把证书设为“始终信任”。"; }

echo
echo "已完成。用于打包："
echo "  GG_SIGN_IDENTITY=\"$NAME\" ./build_app.sh"
/usr/bin/security find-identity -v -p codesigning | /usr/bin/grep -F "$NAME" || {
  echo "注意：没在 codesigning 身份里找到该证书，检查钥匙串信任设置。"; }
