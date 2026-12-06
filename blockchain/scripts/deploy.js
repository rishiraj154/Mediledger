const hre = require("hardhat");
const fs = require("fs");
const path = require("path");

async function main() {
  const MediLedger = await hre.ethers.getContractFactory("MediLedger");
  const contract = await MediLedger.deploy();
  await contract.waitForDeployment();
  const address = await contract.getAddress();
  console.log("MediLedger deployed to:", address);
  // The Flask backend reads this file, so no copy-paste is needed.
  fs.writeFileSync(path.join(__dirname, "..", "deployed.json"), JSON.stringify({ address }, null, 2));
}
main().catch((e) => { console.error(e); process.exit(1); });
