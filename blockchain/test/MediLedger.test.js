const { expect } = require("chai");
const { ethers } = require("hardhat");

describe("MediLedger", function () {
  async function deployFixture() {
    const [owner, writer, stranger] = await ethers.getSigners();
    const Factory = await ethers.getContractFactory("MediLedger");
    const contract = await Factory.deploy();
    await contract.waitForDeployment();
    return { contract, owner, writer, stranger };
  }

  it("sets deployer as owner and authorized writer", async function () {
    const { contract, owner, stranger } = await deployFixture();
    expect(await contract.owner()).to.equal(owner.address);
    expect(await contract.authorizedWriters(owner.address)).to.equal(true);
    expect(await contract.authorizedWriters(stranger.address)).to.equal(false);
  });

  it("allows authorized writer to anchor pseudonymous hashes and emits NewEvent", async function () {
    const { contract, owner } = await deployFixture();
    const patientRef = ethers.keccak256(ethers.toUtf8Bytes("salt:P001"));
    const dataHash = ethers.sha256(ethers.toUtf8Bytes('{"heart_rate":75}'));

    await expect(contract.addEvent("DATA", patientRef, dataHash))
      .to.emit(contract, "NewEvent")
      .withArgs(0, "DATA", patientRef, dataHash, (ts) => ts > 0);

    expect(await contract.eventCount()).to.equal(1);
    const ev = await contract["getEvent(uint256)"](0);
    expect(ev.eventType).to.equal("DATA");
    expect(ev.patientRef).to.equal(patientRef);
    expect(ev.dataHash).to.equal(dataHash);
    expect(ev.performedBy).to.equal(owner.address);
  });

  it("blocks unauthorized accounts and allows owner to manage writers", async function () {
    const { contract, writer, stranger } = await deployFixture();
    const patientRef = ethers.keccak256(ethers.toUtf8Bytes("salt:P002"));
    const dataHash = ethers.sha256(ethers.toUtf8Bytes("payload"));

    await expect(
      contract.connect(stranger).addEvent("ALERT", patientRef, dataHash)
    ).to.be.revertedWith("Not authorized");

    await expect(
      contract.connect(stranger).setWriter(stranger.address, true)
    ).to.be.revertedWith("Only owner");

    await contract.setWriter(writer.address, true);
    await contract.connect(writer).addEvent("ACCESS", patientRef, dataHash);
    expect(await contract.eventCount()).to.equal(1);

    await contract.setWriter(writer.address, false);
    await expect(
      contract.connect(writer).addEvent("ACCESS", patientRef, dataHash)
    ).to.be.revertedWith("Not authorized");
  });

  it("rejects empty eventType, zero dataHash, or out-of-range id", async function () {
    const { contract } = await deployFixture();
    const patientRef = ethers.keccak256(ethers.toUtf8Bytes("salt:P001"));
    const dataHash = ethers.sha256(ethers.toUtf8Bytes("ok"));

    await expect(contract.addEvent("", patientRef, dataHash)).to.be.revertedWith("Empty eventType");
    await expect(contract.addEvent("DATA", patientRef, ethers.ZeroHash)).to.be.revertedWith("Empty dataHash");
    await expect(contract["getEvent(uint256)"](0)).to.be.revertedWith("No such event");
  });
});
