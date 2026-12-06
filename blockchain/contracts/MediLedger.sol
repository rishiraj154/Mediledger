// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

contract MediLedger {
    struct EventRecord {
        uint256 id;
        string eventType;    // DATA, ALERT, ACCESS
        bytes32 patientRef;  // Pseudonymous hash of patient ID (no PHI on-chain)
        bytes32 dataHash;    // SHA-256 hash of canonical off-chain record
        address performedBy;
        uint256 timestamp;
    }

    address public owner;
    mapping(address => bool) public authorizedWriters;
    EventRecord[] private events;

    event WriterUpdated(address indexed writer, bool allowed);
    event NewEvent(
        uint256 indexed id,
        string indexed eventType,
        bytes32 indexed patientRef,
        bytes32 dataHash,
        uint256 timestamp
    );

    modifier onlyOwner() {
        require(msg.sender == owner, "Only owner");
        _;
    }

    modifier onlyAuthorized() {
        require(authorizedWriters[msg.sender], "Not authorized");
        _;
    }

    constructor() {
        owner = msg.sender;
        authorizedWriters[msg.sender] = true;
        emit WriterUpdated(msg.sender, true);
    }

    function setWriter(address _writer, bool _allowed) external onlyOwner {
        require(_writer != address(0), "Zero address");
        authorizedWriters[_writer] = _allowed;
        emit WriterUpdated(_writer, _allowed);
    }

    function addEvent(
        string calldata _eventType,
        bytes32 _patientRef,
        bytes32 _dataHash
    ) external onlyAuthorized returns (uint256) {
        require(bytes(_eventType).length > 0, "Empty eventType");
        require(_dataHash != bytes32(0), "Empty dataHash");

        uint256 id = events.length;
        events.push(EventRecord(id, _eventType, _patientRef, _dataHash, msg.sender, block.timestamp));
        emit NewEvent(id, _eventType, _patientRef, _dataHash, block.timestamp);
        return id;
    }

    function getEvent(uint256 _id) external view returns (EventRecord memory) {
        require(_id < events.length, "No such event");
        return events[_id];
    }

    function eventCount() external view returns (uint256) {
        return events.length;
    }
}
